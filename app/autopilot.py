"""Conservative eligibility rules for unattended newsroom delivery."""

import datetime as dt
import json
import re
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from .pipeline import RetryWork, StopWork

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
PIB_HOSTS = {"pib.gov.in", "www.pib.gov.in"}
RELEASE_PATHS = {"pressreleaseiframepage.aspx", "pressreleasepage.aspx", "pressrelease.aspx", "pressrelesedetail.aspx"}
PIB_INDEX = "https://www.pib.gov.in/AllRelease.aspx?lang=1&reg=3"
REUSE_PERMISSIONS = {"original", "written_permission", "licensed"}
DESTINATIONS = {"facebook":"politicsunfiltered","instagram":"politicsunfiltered2026"}


def release_id(url):
    try:
        parts=urlsplit(url)
        if (parts.scheme!="https" or parts.hostname not in PIB_HOSTS or parts.username is not None
                or parts.port is not None or parts.path.strip("/").lower() not in RELEASE_PATHS):
            return None
        ids=[item for key,values in parse_qs(parts.query).items() if key.lower()=="prid" for item in values]
        if len(ids)==1 and re.fullmatch(r"[0-9]{5,12}",ids[0]):
            return ids[0]
    except ValueError:
        pass
    return None


def original_url(release):
    return f"https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID={release}&lang=2&reg=48"


def read_pib(url, *, release=None):
    for _ in range(4):
        if (urlsplit(url).scheme!="https" or urlsplit(url).netloc.lower() not in PIB_HOSTS
                or (release is not None and release_id(url)!=release)):
            raise StopWork("pib_source_redirect_rejected")
        try:
            response=requests.get(url,timeout=(5,15),allow_redirects=False,
                                  headers={"User-Agent":"Mozilla/5.0","Accept-Language":"en-IN,en"})
        except requests.RequestException as exc:
            raise RetryWork("pib_source_unreachable") from exc
        if response.is_redirect:
            url=urljoin(url,response.headers["Location"])
            continue
        if response.status_code in (408,425,429,500,502,503,504):
            raise RetryWork("pib_source_unreachable")
        if response.status_code!=200 or "text/html" not in response.headers.get("Content-Type","").lower():
            raise StopWork("pib_source_unverified")
        return BeautifulSoup(response.content,"html.parser")
    raise StopWork("pib_source_redirect_rejected")


POLITICS_OR_POLICY = re.compile(
    r"\b(?:elections?|parliament(?:ary)?|lok sabha|rajya sabha|cabinet|"
    r"legislat(?:ion|ive|ure)|bills?|ordinances?|amendments?|"
    r"polic(?:y|ies)|regulations?|schemes?|budgets?|trade (?:deals?|agreements?))\b"
    r"|\bpunjab\b.*\b(?:assembly|government|chief minister|parties|voters?|polls?|coalition|alliance)\b"
    r"|\b(?:assembly|government|chief minister|parties|voters?|polls?|coalition|alliance)\b.*\bpunjab\b",
    re.IGNORECASE,
)


def candidates(now,limit=20):
    page=read_pib(PIB_INDEX)
    ids={}
    today=dt.datetime.fromtimestamp(now,IST).date()
    for item in page.select("div.content-area li"):
        posted=item.select_one(".publishdatesmall")
        link=item.find("a",href=True)
        if not posted or not link:
            continue
        match=re.search(r"\b(\d{1,2} [A-Za-z]{3} 20\d\d)\b",posted.get_text(" ",strip=True))
        if not match:
            continue
        date=dt.datetime.strptime(match[1],"%d %b %Y").date()
        if date!=today:
            continue
        url=urljoin(PIB_INDEX,link["href"])
        rid=release_id(url)
        if rid:
            ids.setdefault(rid,(original_url(rid),link.get_text(" ",strip=True)))
    if not page.select_one(".publishdatesmall"):
        raise RetryWork("pib_index_layout_unverified")
    return sorted(ids.values(),key=lambda item:not POLITICS_OR_POLICY.search(item[1]))[:limit]

def release_metadata(url, now):
    rid=release_id(url)
    if not rid:
        raise StopWork("pib_source_unverified")
    page=read_pib(original_url(rid),release=rid)
    field=page.select_one("input#ltrTitlee")
    timestamp=page.select_one(".ReleaseDateSubHeaddateTime")
    title=" ".join((field.get("value","") if field else "").split())
    if not title:
        raise StopWork("pib_release_title_missing")
    if (not 12<=len(title)<=118 or not re.search(r"[A-Za-z]",title)
            or re.search(r"[\u0900-\u0dff]",title) or "http" in title.lower()):
        raise StopWork("pib_caption_outside_english_template")
    date_text=timestamp.get_text(" ",strip=True) if timestamp else ""
    if not re.search(r"by PIB",date_text,re.I):
        raise StopWork("pib_release_date_missing")
    match=re.search(r"\b(\d{1,2}\s+(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\s+20\d\d)\b",date_text,re.I)
    if not match:
        raise StopWork("pib_release_date_missing")
    date=dt.datetime.strptime(match[1],"%d %b %Y").date()
    today=dt.datetime.fromtimestamp(now,IST).date()
    if not today-dt.timedelta(days=1)<=date<=today:
        raise StopWork("pib_release_outside_freshness_window")
    return {"release_id":rid,"source":original_url(rid),"title":title,"release_date":date.isoformat()}


def caption_for(evidence,clearance=None):
    text="PIB update | "+evidence["title"]
    if clearance:
        if clearance.get("credit"):
            text+="\n\nCredit: "+clearance["credit"]
        if clearance.get("original_url")!=evidence["source"]:
            text+="\n\nReporting source: "+evidence["source"]
    return text


def validate_copy(review,evidence,clearance=None):
    snapshot=json.loads(review["snapshot"])
    if review["kind"]=="image":
        if (snapshot["url"]!=evidence["source"] or release_id(snapshot["url"])!=evidence["release_id"]
                or snapshot["headline"]!=evidence["title"] or snapshot["caption"]!=caption_for(evidence)
                or snapshot.get("format")!="single" or snapshot.get("hashtags")!="#PoliticsUnfiltered #PIB"):
            raise StopWork("caption_does_not_match_verified_source")
        return
    if not clearance:
        raise StopWork("footage_rights_unverified")
    expected=clearance.get("sha256")
    if (clearance.get("basis") not in REUSE_PERMISSIONS or not clearance.get("holder")
            or not clearance.get("documentation")
            or sorted(clearance.get("platforms",[]))!=["facebook","instagram"]
            or clearance.get("original_url")!=snapshot["url"]
            or release_id(clearance.get("reporting_url") or snapshot["url"])!=evidence["release_id"]
            or not re.fullmatch(r"[a-f0-9]{64}",expected or "")
            or [f["sha256"] for f in snapshot["files"]]!=[expected]):
        raise StopWork("footage_rights_unverified")
    credit=clearance.get("credit","")
    if (not isinstance(credit,str) or len(credit)>240
            or (clearance["basis"]=="licensed" and not credit.strip())
            or snapshot["caption"]!=caption_for(evidence,clearance)):
        raise StopWork("caption_or_license_credit_unverified")
