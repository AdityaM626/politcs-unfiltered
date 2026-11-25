from PIL import Image, ImageDraw, ImageFont
from pathlib import Path
import textwrap
ROOT=Path('/app/output'); ROOT.mkdir(parents=True,exist_ok=True)
REG='/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'; BOLD='/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'
def font(n,b=False):return ImageFont.truetype(BOLD if b else REG,n)
def wrap(draw,text,f,width):
    words=str(text).split();lines=[];current=''
    for w in words:
        test=(current+' '+w).strip()
        if draw.textbbox((0,0),test,font=f)[2]>width and current:lines.append(current);current=w
        else:current=test
    if current:lines.append(current)
    return lines

def slide(headline,body,tag,source,index,total,path):
    im=Image.new('RGB',(1080,1350),'#101216');d=ImageDraw.Draw(im)
    d.rectangle((0,0,1080,18),fill='#E53B42')
    d.text((74,75),'POLITICS',font=font(49,True),fill='white');d.text((358,75),'UNFILTERED',font=font(49,True),fill='#FF555B')
    d.rounded_rectangle((74,185,1006,246),radius=13,fill='#B92F39')
    d.text((100,199),tag.upper()[:38],font=font(27,True),fill='white')
    y=305
    size=72
    while size>=39:
        f=font(size,True);lines=wrap(d,headline,f,930)
        if len(lines)*int(size*1.35)<=485:break
        size-=3
    for line in lines[:8]:d.text((74,y),line,font=f,fill='white');y+=int(size*1.34)
    y=max(y+40,770)
    d.rectangle((74,y,1006,y+4),fill='#E53B42');y+=36
    b=font(37);body_lines=wrap(d,body,b,930)
    for line in body_lines[:8]:
        if y>1150:break
        d.text((74,y),line,font=b,fill='#D4D6DC');y+=54
    d.rectangle((74,1222,1006,1224),fill='#454952')
    d.text((74,1252),'SOURCE: '+str(source)[:24],font=font(25,True),fill='#C7C8CE')
    d.text((895,1252),f'{index}/{total}',font=font(29,True),fill='#FF555B')
    im.save(path,'PNG',optimize=True)

def render(draft_id,headline,summary,points,source,format):
    total=4 if format=='carousel' and len(points)>=3 else 1
    paths=[]
    for i in range(total):
        tag='POLICY EXPLAINED' if total>1 else 'NEWS UPDATE'
        title=headline if i==0 else ['WHAT HAPPENED','WHY IT MATTERS','WHAT COMES NEXT'][i-1]
        body=summary if i==0 else points[i-1]
        p=ROOT/f'{draft_id}-{i+1}.png';slide(title,body,tag,source,i+1,total,p);paths.append(p.name)
    return paths
