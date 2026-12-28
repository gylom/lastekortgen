"""Les skannede fraktdokumenter med OCR-motoren i PyMuPDF og medfølgende språkdata."""
from settings import PROFILE, RESOURCES
from base64 import b64encode
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import re

import pymupdf

DATA = RESOURCES / 'tessdata'
COUNTRIES = {'NORWAY','NORGE','SWEDEN','SVERIGE','DENMARK','DANMARK','FINLAND','GERMANY',
             'NETHERLANDS','UNITED KINGDOM','FRANCE','POLAND','ICELAND','BELGIUM'}
PACKAGES = {
    r'st[åa]lfat|steel drum': 'stålfat', r'st[åa]lspann|steel pail': 'Stålspann',
    r'plast(?:ikk)?fat|plastic drum': 'Plastfat', r'plastspann|plastic pail': 'plastspann',
    r'pappeske|cardboard box|fibreboard box': 'pappeske', r'(?:composite[-\s]+)?IBC': 'IBC',
    r'plastic\s+jerr[yi]cans?': 'Plastspann', r'kanne(?:r)?|(?:st[åa]l|plast(?:ikk)?)[- ]?kanner?|jerr[yi]cans?': 'kanne', r'flaske': 'flaske', r'gasstank': 'Gasstank',
}

# Match N.O.S. in the goods description, never in the classification lines.
NOS = re.compile(r'\bN\s*\.?\s*O\s*\.?\s*S\b\s*\.?', re.I)
# The bundled OCR language model may read ≤ as < (and ≥ as >).
# MW is also flagged if the comparison symbol was missed altogether.
TECHNICAL_COMPARISON = re.compile(r'\bMW\b|[<>≤≥]', re.I)

def technical_name(details, un):
    # Rejoin a name wrapped after a hyphen without inserting a space.
    text = ''
    for line in details:
        line = line.strip()
        if not line: continue
        if re.match(r'^CLASS\b', line, re.I): break
        text += ('' if not text or text.endswith('-') else ' ') + line
    marker = NOS.search(text)
    required = bool(marker) or un in ('3077','3082')
    if not marker: return '', required
    tail = text[marker.end():].lstrip(' ,;:')
    if not tail.startswith('('): return '', required
    # A description may have multiple groups, e.g. (maling)(chemical (MW...)).
    # Strip a single enclosing pair only. Never return a partial first group.
    depth = groups = 0
    tail = tail.rstrip(' ,;.')
    for i, char in enumerate(tail):
        if char == '(':
            if depth == 0:
                groups += 1
                start = i
            depth += 1
        elif char == ')':
            depth -= 1
            if depth < 0 or (depth == 0 and not tail[start+1:i].strip()):
                return '', required
        elif depth == 0 and char not in ' ,;':
            return '', required
    if depth or not groups or not tail.endswith(')'): return '', required
    return (tail[1:-1].strip() if groups == 1 else tail), required

def engine():
    return (DATA/'eng.traineddata').is_file()

def scan_file(path, index):
    """Hver prosess åpner sin egen PDF og returnerer bare resultatet."""
    with pymupdf.open(path) as document:
        return scan(document[index])

def empty():
    return dict(post='',land='',address='',rows=[],note='',review=False,kind='ukjent')

def lines(words):
    """Grupper ord fra samme trykte rad, selv når OCR deler radens kolonner."""
    bands=[]
    for word in sorted(words,key=lambda w:(w[1]+w[3])/2):
        mid=(word[1]+word[3])/2
        if not bands or abs(mid-bands[-1][0])>3.6:
            bands.append((mid,[]))
        bands[-1][1].append(word)
    return [(y,sorted(ws,key=lambda w:w[0])) for y,ws in bands]

def string(words):
    return ' '.join(w[4] for w in words)

def waybill_table(words,width,height):
    bands=lines(words)
    for y,header in bands:
        labels=string(header).upper()
        if 'MENGDE' not in labels or 'POENG' not in labels or 'TUN' not in labels:
            continue
        result=empty()
        result.update(kind='ADR',review=True,layout='waybill',
                      note='Fraktbrev med farlig gods. Avstem mottakerland og alle linjer i farlig gods-tabellen.')
        codes=set()
        for word in words:
            if .18 < word[1]/height < .21 and word[0]/width < .15:
                codes.update(re.findall(r'(?<!\d)\d{4}(?!\d)',word[4]))
        result['post']=next(iter(codes)) if len(codes)==1 else ''
        for mid,ws in bands:
            if mid<=y: continue
            if 'TOTALPOENG' in string(ws).upper(): break
            def col(left,right):
                return string([w for w in ws if left<=w[0]/width<right]).strip(' |')
            un=re.search(r'\bUN\s*(\d{4})\b',col(.15,.25),re.I)
            if not un: continue
            quantity=re.match(r'^(\d+)\s*/',col(.025,.18))
            weight=re.fullmatch(r'(\d+(?:[.,]\d+)?)\s*kg',col(.76,.87),re.I)
            pg=col(.62,.69).upper()
            tunnel=col(.69,.76).upper()
            result['rows'].append(dict(qty=quantity[1] if quantity else '',un=un[1],
                pack='IBC' if 'IBC' in col(.025,.18).upper() else '',technicalName='',nosRequired=un[1] in ('3077','3082') or bool(NOS.search(string(ws))),pg={'I':'1','II':'2','III':'3'}.get(pg,''),
                pgAbsent=False,tunnel=tunnel if re.fullmatch('[A-E](/[A-E])?',tunnel) else '',
                kg=weight[1].replace(',','.') if weight else '',slot='',row_y=mid,
                sourceBox=[.035,(mid-5)/height,.95,min(1,(mid+12)/height)]))
        return result

def loading_list(words, height, text):
    # A title alone is not enough. Require the shipment-list structure as well.
    heading = string([w for w in words if w[1] < height * .15]).upper()
    if not re.search(r'\bLASTE\s*L[I1L]STE\b', heading):
        return None
    result = empty()
    compact = re.sub(r'[^A-Z0-9]', '', text)
    dangerous = (re.search(r'\bU\s*N[. :#-]*[0-9OIL](?:\s*[0-9OIL]){3}', text)
                 or re.search(r'\b(?:ADR|CLASS|KLASSE|FARESEDLER|FARESEDDEL|PG)\b', text)
                 or NOS.search(text)
                 or any(key in compact for key in ('FARLIGGODS','DANGEROUSGOODS','GEFAHRG',
                                                    'EMBALLASJEGRUPPE','UNNUMMER','UNNR','TUNNELKODE')))
    # The faint v in Godsavsender can disappear on a rescanned A4.
    sender = any(key in compact for key in ('GODSAVSENDER','GODSASENDER','DSVROAD'))
    totals = 'ANTSENDINGER' in compact and ('TOTVEKT' in compact or 'TOTVOLUM' in compact)
    shipments = len(re.findall(r'(?<!\d)\d{15,20}(?!\d)',text))
    if not dangerous and sender and (totals or shipments >= 2):
        result.update(kind='lasteliste',note='Lasteliste uten gjenkjente ADR-varelinjer.')
    else:
        result.update(review=True,note='Mulig lasteliste med uavklart innhold. Kontroller originalen.')
    return result

def parse(words,width,height):
    result=empty()
    upper=string([w for w in words if w[1]<height*.24]).upper()
    if 'DANGEROUS GOODS' not in upper and 'GEFAHRG' not in upper:
        text=string(words).upper()
        table=waybill_table(words,width,height)
        if table is not None: return table
        if any(token in text for token in ('TOTALPOENG','TUN-KODE','EMB-GR','VAREBETEGNELSE',*PROFILE['review_words'])):
            result.update(review=True,note='Mulig farlig gods-tabell. Avstem og registrer varelinjene.')
            return result
        listing = loading_list(words, height, text)
        if listing is not None: return listing
        markers=['TRANSPORTPRODUKT','LEVERINGSBETING','FRAKTBEREGN','MOTTAKERS','GODSET MOTTATT','EDI-SENDING']
        if ('BESTEMMELSESTOLLSTED' in text and 'VARENUMMER' in text and 'PROSEDYRE' in text
                and not re.search(r'\bUN\s*\d{4}',text)):
            result.update(kind='tolldeklarasjon',note='Tolldeklarasjon. Kontroller siden før du bekrefter at den skal utelates.')
        elif sum(marker in text for marker in markers)>=2 and not re.search(r'\bUN\s*\d{4}',text):
            result.update(kind='fraktbrev',note='Fraktbrev uten gjenkjente UN-linjer.')
        else: result['note']='Ukjent sideoppsett. Kontroller originalen og registrer eventuelle varelinjer.'
        return result
    result['kind']='ADR'
    reference=re.search(r'\b'+re.escape(PROFILE['ref_prefix'])+r'[0-9O]{7,14}\b',upper)
    result['reference']=reference[0].replace('O','0') if reference else ''
    address=lines([w for w in words if width*.53<w[0] and height*.09<w[1]<height*.22])
    for _,ws in address:
        text=string(ws).strip(' |:_')
        if text.lower().startswith('gross weight'): break
        match=re.match(r'^(?:[A-Z]{1,3}-)?(\d{4,6}(?: \d{2})?)\s+(?:[^\W\d_]|[@®](?=[A-Z]))',text,re.I)
        if match: result['post']=match[1]
        if text.upper() in COUNTRIES: result['land']=text.upper()
    result['address']='\n'.join(string(ws) for _,ws in address)
    anchors=[w[3] for w in words if w[4].strip('.,').lower() in ('verpackung','package') and w[0]<width*.27 and w[1]>height*.25]
    top=max(anchors) if anchors else height*.395
    table=lines([w for w in words if w[1]>top and w[1]<height*.97])
    blocks=[]
    for y,ws in table:
        left=string([w for w in ws if w[0]<width*.104]).strip(' |')
        description=string([w for w in ws if width*.104<=w[0]<width*.82]).strip(' |')
        weight=string([w for w in ws if w[0]>=width*.82]).replace(' ','').strip('|')
        pack=next((value for pattern,value in PACKAGES.items() if re.match('(?:'+pattern+r')\b',description,re.I)),'')
        if pack or (left.isdigit() and description):
            m=re.fullmatch(r'(\d{1,3}(?:[,.]\d{3})*|\d+)[.,](\d{2})',weight)
            kg=re.sub(r'[.,]','',m[1])+'.'+m[2] if m else ''
            blocks.append((dict(qty=left if left.isdigit() else '',pack=pack,kg=kg,slot='',row_y=y),[]))
        elif blocks:
            blocks[-1][1].append(description)
    for idx,(row,details) in enumerate(blocks):
        y=row['row_y']
        next_y=blocks[idx+1][0]['row_y'] if idx+1<len(blocks) else height
        # End at the last description or classification line in this goods block.
        printed=[line_y for line_y,ws in table if y<=line_y<next_y-4
                 and any(width*.104<=w[0]<width*.82 for w in ws) and line_y<height*.92]
        bottom=min(next_y-5,max(printed,default=y)+5)
        row['sourceBox']=[.05,max(0,(y-5)/height),.95,min(1,max(bottom,y+5)/height)]
        row['numberBand']=[(y-5)/height,(y+5)/height]

        content=' '.join(details)
        un=re.search(r'\bUN\s*(\d{4})\b',content,re.I)
        pg=re.search(r'\bPG\s*(III|II|I|[123])\b',content,re.I)
        tunnel=re.search(r'\(\s*([B-E](?:\s*/\s*[B-E])?|[-–])\s*\)',content,re.I)
        name, required = technical_name(details,un[1] if un else '')
        row.update(technicalName=name,nosRequired=required,un=un[1] if un else '',pg={'I':'1','II':'2','III':'3'}.get(pg[1],pg[1]) if pg else '',
                   pgAbsent=bool(re.search(r'CLASS\s+[\d.]+\s*,\s*,',content,re.I)),
                   tunnel=tunnel[1].replace(' ','') if tunnel else '')
        result['rows'].append(row)
    mentions=len(re.findall(r'\bUN\s*\d{4}',string(words),re.I))
    result['review']=not anchors or len(blocks)!=mentions or not blocks
    result['note']='Kontroller markerte felt mot originalen.' if blocks else 'Ingen sikre varelinjer funnet. Kontroller originalen.'
    return result

def scan(page):
    if not engine(): raise ValueError('Språkfilen resources/tessdata/eng.traineddata mangler. Pakk ut hele programmet.')
    def at(dpi):
        tp=page.get_textpage_ocr(full=True,dpi=dpi,tessdata=str(DATA))
        return parse(tp.extractWORDS(),page.rect.width,page.rect.height)
    reads=[]
    def remember(dpi):
        result=at(dpi)
        # Consensus updates its input dictionaries. Preserve the original evidence.
        reads.append([row.copy() for row in result['rows']])
        return result
    result=compare_reads(remember(215),remember(275),lambda:remember(310))
    recover_numbers(page,result,reads)
    for row in result['rows']:row.pop('row_y',None)
    return result

def number_crop(page,y,key,dpi):
    width=page.rect.width
    left,right=(.055,.102) if key=='qty' else (.832,.952)
    rect=pymupdf.Rect(left*width,y-5.0,right*width,y+5.0)
    pix=page.get_pixmap(dpi=dpi,clip=rect,colorspace=pymupdf.csGRAY)
    return Image.frombytes('L',(pix.width,pix.height),pix.samples)

def read_number(image,key,dpi):
    # A printed word gives the OCR engine a baseline for isolated short numbers.
    image=image.filter(ImageFilter.MedianFilter(3)).point(lambda v: 255 if v>170 else 0)
    pad=image.height
    label_width=dpi//2
    line=Image.new('L',(label_width+image.width+dpi//2,5*pad),255)
    line.paste(image,(label_width,2*pad))
    draw=ImageDraw.Draw(line)
    font=ImageFont.load_default(size=round(dpi*.09))
    for label,y in [('Original document field',pad),('Value',2.5*pad),('End of field',4*pad)]:
        draw.text((12,y),label,font=font,fill=0,anchor='lm')
    pix=pymupdf.Pixmap(pymupdf.csRGB,line.width,line.height,line.convert('RGB').tobytes(),False)
    pix.set_dpi(dpi,dpi)
    try:
        with pymupdf.open('pdf',pix.pdfocr_tobytes(tessdata=str(DATA))) as doc:
            words=doc[0].get_text('words')
            scale=doc[0].rect.height/line.height
            parts=[w[4] for w in words if w[0]>=label_width*scale-1 and
                   2*pad*scale < (w[1]+w[3])/2 < 3*pad*scale]
    except RuntimeError:
        return ''  # Keep the rest of the page and show the crop for review.
    match=re.fullmatch(r'([0-9.,]+)',''.join(parts))
    if not match:return ''
    raw=match[1]
    if key=='qty': return raw if re.fullmatch(r'[1-9]\d*',raw) else ''
    m=re.fullmatch(r'(\d{1,3}(?:[.,]\d{3})*|\d+)[.,](\d{2})',raw)
    return re.sub(r'[.,]','',m[1])+'.'+m[2] if m else ''

def recover_numbers(page,result,reads):
    rows=result['rows']
    if not rows or result['review'] or any(len(original)!=len(rows) for original in reads):return
    for i,row in enumerate(rows):
        sources=[original[i] for original in reads]
        if not row['un'] or not row['pack'] or any(
                abs(r['row_y']-row['row_y'])>2 or r['un']!=row['un'] for r in sources):
            continue
        for key in ('qty','kg'):
            if row[key]:continue
            original=number_crop(page,row['row_y'],key,360)
            confirmed=read_number(original,key,360)
            if confirmed and any(r[key]==confirmed for r in sources):
                second=number_crop(page,row['row_y'],key,300)
                if read_number(second,key,300)==confirmed:
                    row[key]=confirmed
                    continue
            buf=BytesIO()
            original.save(buf,format='PNG')
            row.setdefault('fieldImages',{})[key]=b64encode(buf.getvalue()).decode('ascii')

def compare_reads(a,b,read_again):
    # Only compare individual fields when the reads agree on the row boundaries.
    if a['kind']=='ADR' and b['kind']=='ADR' and len(a['rows'])==len(b['rows']) and a['rows']:
        fields=('qty','un','kg','pack','pg','pgAbsent','tunnel','technicalName','nosRequired')
        pairs=list(zip(a['rows'],b['rows']))
        if a['post']!=b['post'] or a['land']!=b['land'] or any(
                first[k]!=second[k] for first,second in pairs for k in fields):
            third=read_again()
            if third['kind']=='ADR' and len(third['rows'])==len(a['rows']):
                def confirm(first,second,last,keys):
                    for key in keys:
                        if first[key]!=second[key] and last[key] in (first[key],second[key]):
                            first[key]=second[key]=last[key]
                confirm(a,b,third,('post','land'))
                for idx,(first,second) in enumerate(pairs):
                    last=third['rows'][idx]
                    if first['un']==second['un']==last['un'] and first['un']:
                        required = first['nosRequired'] or second['nosRequired'] or last['nosRequired']
                        confirm(first,second,last,tuple(k for k in fields if k!='nosRequired'))
                        first['nosRequired']=second['nosRequired']=required
    return reconcile(a,b)

def reconcile(first,second):
    if first['kind']!='ADR' and second['kind']!='ADR':
        if first['kind']!=second['kind']:
            first.update(kind='ukjent',review=True,note='Uavklart sidetype. Kontroller originalen.')
        return first
    if first['kind']!='ADR' or len(first['rows'])<len(second['rows']):
        first,second=second,first
    for key in ('post','land'):
        if first[key]!=second[key]: first[key]=''
    if len(first['rows'])!=len(second['rows']) or first['kind']!=second['kind']:
        first['review']=True
        first['note']='OCR-avlesningene fant ulikt antall linjer eller ulik sidetype. Avstem alle linjer mot originalen.'
    else:
        for row,other in zip(first['rows'],second['rows']):
            row['nosRequired']=row['nosRequired'] or other['nosRequired']
            for key in ('qty','pack','un','pg','tunnel','kg','pgAbsent','technicalName'):
                if row[key]!=other[key]: row[key]=False if key=='pgAbsent' else ''
    first['review'] |= second['review']
    for row in first['rows']:
        row['technicalNameReview']=bool(TECHNICAL_COMPARISON.search(row.get('technicalName','')))
    return first
