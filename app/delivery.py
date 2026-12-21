"""Existing n8n Gmail transport and Buffer's official binary-upload API."""

import base64
import json
import os
import re
from urllib.parse import urlsplit

import requests

from .pipeline import RetryWork, StopWork, Uncertain
from .autopilot import DESTINATIONS
from .reel_buffer import GRAPHQL_URL, UPLOAD_URL

CREATE_POST = """
mutation CreateApprovedPost($input: CreatePostInput!) {
 createPost(input:$input) {
  __typename
  ... on PostActionSuccess { post { id } }
  ... on MutationError { message }
 }
}
"""


def identifier(value):
    if not isinstance(value,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",value):
        raise ValueError("Invalid provider identifier")
    return value


class Delivery:
    def __init__(self, review_message):
        self.review_message=review_message

    @staticmethod
    def review_enabled():
        return os.getenv("PU_REVIEW_EMAIL_ENABLED")=="true"

    @staticmethod
    def buffer_enabled():
        return os.getenv("PU_BUFFER_DELIVERY_ENABLED")=="true"

    def send_review(self,review):
        url,key,recipient=(os.getenv(name) for name in
                          ("N8N_EMAIL_WEBHOOK_URL","N8N_EMAIL_WEBHOOK_KEY","REVIEW_EMAIL"))
        if not url or not key or not recipient:
            raise StopWork("gmail_sender_unconfigured")
        subject,text=self.review_message(review)
        try:
            response=requests.post(url,headers={"x-email-key":key},
                json={"to":recipient,"subject":subject,"message":text},
                timeout=(5,60),allow_redirects=False)
        except requests.ConnectTimeout as exc:
            raise RetryWork("gmail_webhook_unreachable") from exc
        except requests.ConnectionError as exc:
            if isinstance(exc.__cause__,ConnectionRefusedError) or "Failed to establish a new connection" in str(exc):
                raise RetryWork("gmail_webhook_unreachable") from exc
            raise Uncertain("gmail_delivery_unconfirmed") from exc
        except requests.RequestException as exc:
            raise Uncertain("gmail_delivery_unconfirmed") from exc
        if response.status_code in (401,403):
            raise StopWork("gmail_authorization_required")
        if response.status_code in (404,429):
            raise RetryWork("gmail_webhook_unavailable")
        if response.status_code!=200:
            raise Uncertain("gmail_delivery_unconfirmed")
        try:
            result=response.json()
            if isinstance(result,list) and len(result)==1:
                result=result[0]
            if not isinstance(result,dict) or not re.fullmatch(r"[a-fA-F0-9]{10,32}",str(result.get("id",""))):
                raise ValueError("Missing Gmail message ID")
        except (ValueError,TypeError) as exc:
            raise Uncertain("gmail_delivery_unconfirmed") from exc
        return result["id"]

    @staticmethod
    def auth():
        token=os.getenv("BUFFER_ACCESS_TOKEN")
        if not token:
            raise StopWork("buffer_credentials_missing")
        return {"Authorization":"Bearer "+token}

    def graph(self,query,variables,*,mutation=False):
        headers=self.auth()
        try:
            response=requests.post(GRAPHQL_URL,headers=headers,json={"query":query,"variables":variables},
                                   timeout=(5,30),allow_redirects=False)
        except requests.ConnectTimeout as exc:
            raise RetryWork("buffer_connect_timeout") from exc
        except requests.RequestException as exc:
            raise (Uncertain("buffer_outcome_unconfirmed") if mutation else RetryWork("buffer_lookup_unavailable")) from exc
        if response.status_code in (401,403):
            raise StopWork("buffer_authorization_required")
        if response.status_code==429:
            raise RetryWork("buffer_rate_limited")
        if response.status_code!=200:
            raise Uncertain("buffer_outcome_unconfirmed") if mutation else RetryWork("buffer_lookup_unavailable")
        try:
            body=response.json()
            if body.get("errors") or not isinstance(body.get("data"),dict):
                raise ValueError("Invalid Buffer response")
            return body["data"]
        except (ValueError,AttributeError) as exc:
            raise (Uncertain("buffer_outcome_unconfirmed") if mutation else RetryWork("buffer_lookup_unavailable")) from exc

    def destination(self, service):
        # Resolve the existing organization and configured channel IDs before uploading.
        target=os.getenv(f"BUFFER_{service.upper()}_CHANNEL_ID")
        if not target:
            raise StopWork("buffer_destination_missing")
        orgs=self.graph("query { account { organizations { id } } }",{})["account"]["organizations"]
        fixed=os.getenv("BUFFER_ORGANIZATION_ID")
        matches=[]
        for org in orgs:
            if fixed and fixed!=org["id"]:
                continue
            oid=identifier(org["id"])
            channels=self.graph(
                'query { channels(input:{organizationId:"'+oid+'"}) { id service type name externalLink isDisconnected isLocked } }',{}
            )["channels"]
            for channel in channels:
                url=urlsplit(channel.get("externalLink") or "")
                names={(channel.get("name") or "").lstrip("@").casefold()}
                if url.hostname in {f"{service}.com",f"www.{service}.com"}:
                    names.add(url.path.strip("/").casefold())
                if (channel["id"]==target and channel["service"]==service
                        and DESTINATIONS[service] in names
                        and (service!="facebook" or channel.get("type")=="page")
                        and not channel["isDisconnected"] and not channel["isLocked"]):
                    matches.append((oid,identifier(target)))
        if len(matches)!=1:
            raise StopWork("buffer_destination_unverified")
        return matches[0]

    def upload(self,review,channel,paths):
        org,target=self.destination(channel)
        headers=self.auth()
        kind="image" if review["kind"]=="image" else "video"
        assets=[]
        for path in paths:
            metadata={"filename":"review"+path.suffix,"organizationId":org}
            try:
                with path.open("rb") as file:
                    response=requests.post(UPLOAD_URL,data=file,headers={
                        **headers,"Tus-Resumable":"1.0.0","Content-Type":"application/offset+octet-stream",
                        "Upload-Length":str(path.stat().st_size),
                        "Upload-Metadata":",".join(f"{k} {base64.b64encode(v.encode()).decode()}" for k,v in metadata.items()),
                    },timeout=(5,90),allow_redirects=False)
            except (OSError,requests.RequestException) as exc:
                # A failed asset upload has not created a post.
                raise RetryWork("buffer_asset_upload_unavailable") from exc
            if response.status_code in (401,403):
                raise StopWork("buffer_asset_permission_required")
            if response.status_code==429 or response.status_code>=500:
                raise RetryWork("buffer_asset_upload_unavailable")
            if response.status_code!=201:
                raise StopWork("buffer_asset_rejected")
            try:
                asset=response.json()
                if asset.get("type")!=kind or asset.get("status")!="ready":
                    raise ValueError("Unexpected asset")
                assets.append(identifier(asset.get("id")))
            except (ValueError,AttributeError) as exc:
                raise StopWork("buffer_asset_not_ready") from exc
        snapshot=json.loads(review["snapshot"])
        text="\n\n".join(filter(None,(snapshot["caption"],snapshot.get("hashtags"),
                                     "Source: "+snapshot["url"])))
        return {"org":org,"target":target,"asset_ids":assets,"kind":kind,"text":text}

    def submit(self,review,channel,data):
        media=[{data["kind"]:{"id":asset}} for asset in data["asset_ids"]]
        if data["kind"]=="video":
            layout="reel"
        else:
            layout="carousel" if channel=="instagram" and len(media)>1 else "post"
        metadata={"type":layout}
        if channel=="instagram":
            metadata["shouldShareToFeed"]=True
        result=self.graph(CREATE_POST,{"input":{
            "channelId":data["target"],"text":data["text"],"assets":media,
            "mode":"shareNow","schedulingType":"automatic","needsApproval":False,"saveToDraft":False,
            "metadata":{channel:metadata},
        }},mutation=True).get("createPost")
        if isinstance(result,dict) and result.get("__typename")=="PostActionSuccess":
            try:
                return identifier((result.get("post") or {}).get("id"))
            except ValueError as exc:
                raise Uncertain("buffer_outcome_unconfirmed") from exc
        if isinstance(result,dict) and "message" in result:
            raise StopWork("buffer_post_rejected")
        raise Uncertain("buffer_outcome_unconfirmed")

    def reconcile(self,review,channel,data):
        org,target=identifier(data["org"]),identifier(data["target"])
        cursor=None
        matches=[]
        for _ in range(5):
            result=self.graph(
                'query FindApprovedPost($after: String) { posts(first:50, after:$after, input:{organizationId:"'
                +org+'",filter:{channelIds:["'+target+'"]}}) { edges { node { id text channelId assets { id } } } '
                'pageInfo { hasNextPage endCursor } } }',{"after":cursor}
            )["posts"]
            for edge in result["edges"]:
                post=edge["node"]
                if (post["channelId"]==target and post["text"]==data["text"]
                    and [item["id"] for item in post["assets"]]==data["asset_ids"]):
                    matches.append(identifier(post["id"]))
            if not result["pageInfo"]["hasNextPage"]:
                if len(matches)>1:
                    raise StopWork("buffer_multiple_matching_posts")
                return matches[0] if matches else None
            cursor=result["pageInfo"]["endCursor"]
        raise RetryWork("buffer_outcome_unconfirmed")

    def delivery(self,post_id):
        result=self.graph("query Verify($id: PostId!) { post(input:{id:$id}) { id status } }",
                          {"id":identifier(post_id)})["post"]
        if result["id"]!=post_id:
            raise RetryWork("buffer_delivery_unconfirmed")
        return result["status"].lower()
