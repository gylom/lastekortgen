"""Les skannede fraktdokumenter med OCR-motoren i PyMuPDF og medfølgende språkdata."""
from settings import PROFILE, RESOURCES
from base64 import b64encode
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import re
from time import perf_counter
from decimal import Decimal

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

def _mid(word):
    return (word[1] + word[3]) / 2


def _logistra_header(words, width, height):
    """Anchor the Logistra form to its columns, including reduced fax copies."""
    for w in words:
        if w[4].strip('_').upper() != 'MENGDE' or _mid(w) < .4 * height:
            continue
        x, y = w[0], _mid(w)
        band = [a for a in words if abs(_mid(a)-y) < 5]
        labels = string(band).upper()
        if not all(t in labels for t in ('UNNR', 'EMB-GR', 'TUN-KODE', 'VAREBETEGNELSE')):
            continue
        un = next(a for a in band if 'UNNR' in a[4].upper())
        scale = (x-un[0])/346.5
        if (.8 < scale < 1.2 and .68*width < x < .86*width and
                any('TUN-KODE' in a[4].upper() and abs(a[0]-x+48*scale)<5 for a in band)):
            return x, y, scale
    return None


def _agreement(items):
    values = [v for v in items if v]
    for v in values:
        if values.count(v) >= 2 and values.count(v)*2 > len(values):
            return v
    return ''


def _form_image(page, rect, dpi):
    pix = page.get_pixmap(dpi=dpi, clip=pymupdf.Rect(rect), colorspace=pymupdf.csGRAY)
    return Image.frombytes('L', (pix.width, pix.height), pix.samples)


def _field_strip(page, boxes, dpi):
    """Batch isolated cells into one small in-memory OCR call per resolution."""
    step = int(dpi*.22)
    canvas = Image.new('L', (int(2.6*dpi), step*(len(boxes)+2)), 255)
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default(size=round(dpi*.1))
    for i, box in enumerate(boxes, 1):
        im = _form_image(page, box, dpi).filter(ImageFilter.MedianFilter(3))
        im = im.point(lambda v: 255 if v > 165 else 0)
        canvas.paste(im, (dpi//2, i*step-im.height//2))
        draw.text((12, i*step), 'Value', font=font, fill=0, anchor='lm')
        draw.text((int(1.75*dpi), i*step), 'Original', font=font, fill=0, anchor='lm')
    pix = pymupdf.Pixmap(pymupdf.csRGB, canvas.width, canvas.height, canvas.convert('RGB').tobytes(), False)
    pix.set_dpi(dpi, dpi)
    with pymupdf.open('pdf', pix.pdfocr_tobytes(tessdata=str(DATA))) as doc:
        words = doc[0].get_text('words')
        scale = doc[0].rect.height/canvas.height
        return [''.join(w[4] for w in words if .48*dpi*scale < w[0] < 1.68*dpi*scale
                        and abs(_mid(w)/scale-i*step) < .43*step)
                for i in range(1, len(boxes)+1)]


def _roman_group(page, rect, dpi):
    # Tiny Roman numerals often come back as "Ml" or "ut". Only accept
    # separate, evenly spaced strokes in the EMB-GR column.
    im = _form_image(page, rect, dpi).point(lambda p: int(p < 145))
    pixels = im.transpose(Image.Transpose.TRANSPOSE).tobytes()
    strokes = []
    for i in range(im.width):
        if sum(pixels[i*im.height:(i+1)*im.height]) > dpi*.041:
            if not strokes or strokes[-1][1] != i-1:
                strokes.append([i, i])
            strokes[-1][1] = i
    if len(strokes) not in (1, 2, 3):
        return ''
    if any(not .004*dpi <= b-a+1 <= .019*dpi for a,b in strokes):
        return ''
    if any(not .017*dpi <= b[0]-a[0] <= .04*dpi for a,b in zip(strokes, strokes[1:])):
        return ''
    return str(len(strokes))


def _waybill_fields(words, header):
    x,y,s = header
    # Relative coordinates are in points on the unscaled printed form.
    table = [(cy, cells) for cy,cells in lines(words) if y+5*s < cy < y+126*s]
    rows = []
    for cy,cells in table:
        if re.search('TOTALPOENG|FORTSETTES|MELDING TIL', string(cells), re.I):
            break
        def col(l, r):
            return string([w for w in cells if x+l*s <= w[0] < x+r*s]).strip(' _|')
        un = re.search(r'UN\s*(\d{4})(?!\d)', col(-413,-309), re.I)
        desc = col(-311,-146)
        if not un:
            if rows and 4*s < cy-rows[-1]['row_y'] < 15*s and desc:
                rows[-1]['desc'] += ' ' + desc
            continue
        amount = re.fullmatch(r'(\d+(?:[.,]\d+)?)\s*k[gGiI]', col(-6,45), re.I)
        package = re.match(r'([1-9]\d*)\s*/\s*([\w-]+)', col(-408,-350), re.I)
        tunnel = col(-54,-9).upper().replace(' ', '')
        if tunnel == 'DIE':
            tunnel = 'D/E'
        group = col(-93,-56)
        rows.append(dict(row_y=cy, un=un[1], desc=desc,
                         kg=amount[1].replace(',', '.') if amount else '',
                         qty=package[1] if package else '', code=package[2] if package else '',
                         pg={'I':'1','II':'2','III':'3','1':'1','2':'2','3':'3'}.get(group,''),
                         tunnel=tunnel if re.fullmatch(r'[A-E](?:/[A-E])?|-',tunnel) else ''))
    return rows


def _logistra(page, sources):
    """Logistra ADR amounts come from MENGDE, never freight weight or POENG."""
    result = empty()
    result.update(kind='ADR', layout='waybill', review=True)
    _, header = sources[0]
    x,y,s = header
    width, height = page.rect.width, page.rect.height
    def box(l,t,r,b):
        return (x+l*s, y+t*s, x+r*s, y+b*s)
    def region(ws, top, bottom):
        return string([w for w in ws if y+top*s < _mid(w) < y+bottom*s])
    texts = [string(ws) for ws,h in sources]
    report = any('SENDERAPPORT' in v.upper() for v in texts)
    refs, parts = [], []
    for ws,h in sources:
        ref = re.search(r'\(401\)\s*((?:\d\s*){17})(?!\d)',region(ws,-438,-407))
        part = re.search(r'\(\s*(\d{1,2}/\d{1,2})',region(ws,-22,-6))
        refs.append(re.sub(r'\s','',ref[1]) if ref else '')
        parts.append(part[1] if part else '')
    part, ref = _agreement(parts), _agreement(refs)
    if ref:
        result['reference'] = ref + (' del '+part if part else '')
    notes = []
    if report:
        notes.append('Senderapport med fraktbrev. Utelat kopien hvis originalen også er med.')
    if part:
        notes.append('Fraktbrev del '+part+'. Avstem alle delene og utelat eventuelle kopier.')
    notes.append('Kontroller land, antall, emballasje, mengde og alle varelinjer mot originalen.')
    result['note'] = ' '.join(notes)
    tables = [_waybill_fields(ws,h) for ws,h in sources]
    base = max(tables,key=len)
    if not base or len(base) > 12 or y-308*s < 0 or x-422*s < 0:
        return result
    # Read both address blocks independently. The sender is above both.
    boxes = [box(-422,t-5.7,-391,t+5.6) for t in (-301,-229)]
    for row in base:
        t = (row['row_y']-y)/s
        boxes += [box(-405,t-4,-377,t+4.9), box(-51,t-5,-26,t+4)]
    # Supplement the full entry with an isolated first digit only for BRF
    # labels whose slash has merged with a narrow leading 1 in both scans.
    for row in base:
        t = (row['row_y']-y)/s
        boxes.append(box(-405,t-4,-400,t+5))
    try:
        strips = [_field_strip(page, boxes, dpi) for dpi in (350,400)]
    except (RuntimeError, ValueError, OSError):
        strips = []
    codes = []
    for k in (0,1):
        candidates = [re.fullmatch(r'[^0-9]*(\d{4})[^0-9]*',line[k]) for line in strips]
        codes.append(_agreement(m[1] for m in candidates if m))
    if codes[1] and (not codes[0] or codes[0] == codes[1]):
        result['post'] = codes[1]
    if len({len(t) for t in tables}) != 1:
        notes.append('Ulikt antall varelinjer ved OCR. Avstem alle linjene.')
    check_names = False
    for i,row in enumerate(base):
        cy = row['row_y']
        matches = []
        for table in tables:
            aligned = [r for r in table if abs(r['row_y']-cy) < 5*s]
            if len(aligned) == 1:
                matches.append(aligned[0])
        def vote(k):
            return _agreement(r[k] for r in matches)
        un = vote('un')
        matches = [r for r in matches if un and r['un'] == un]
        t = (cy-y)/s
        packaging = [line[2+2*i].lstrip("‘'| ") for line in strips]
        parsed = [re.match(r'^([1-9]\d*)/([a-zA-Z]+)',v) for v in packaging]
        qty = _agreement(a[1] for a in parsed if a)
        if not qty and len({r['qty'] for r in matches if r['qty']}) == 1:
            qty = vote('qty')
        if not qty and strips and all(re.match(r'^(?:1/|[UITl]?)BRF-', v, re.I) for v in packaging):
            singles = [line[2+2*len(base)+i].rstrip(',.') for line in strips]
            if singles == ['1','1'] and not any(r['qty'] for r in matches):
                qty = '1'
        code = vote('code') or _agreement(a[2] for a in parsed if a)
        pack = ''
        if code.lower() == 'pakke':
            pack = 'Pakke'
        else:
            pack = next((v for pattern,v in PACKAGES.items()
                         if re.fullmatch(pattern,code,re.I)), '')
        tunnel = vote('tunnel')
        if not tunnel:
            tunnel = _agreement(line[3+2*i] for line in strips)
            if not re.fullmatch(r'[A-E](?:/[A-E])?|-',tunnel):
                tunnel = ''
        pg = vote('pg')
        try:
            bars = _agreement(_roman_group(page, box(-90,t-5,-70,t+4), dpi) for dpi in (350,400))
            if bars:
                pg = bars if not pg or pg==bars else ''
        except (RuntimeError,ValueError,OSError):
            pass
        names, drafts = [], []
        required = un in ('1987','1993','3077','3082')
        for r in matches:
            desc = re.sub(r'\bN[., ]*O[., ]*S[.,]*', 'N.O.S.', r['desc'], flags=re.I)
            if NOS.search(desc):
                required = True
                name, _ = technical_name([desc],un)
                names.append(name)
                # A skewed ruling often eats only the closing parenthesis.
                # Offer an unclosed simple list as a draft for review only.
                tail = desc[NOS.search(desc).end():].strip().rstrip('’')
                if (not name and tail.startswith('(') and
                        re.fullmatch(r'[\w .+/-]+(?:, *[\w .+/-]+)+',tail[1:])):
                    drafts.append(tail[1:].strip())
        name = _agreement(names)
        if not name and not any(names) and _agreement(drafts):
            name = _agreement(drafts)
            check_names = True
        item = dict(un=un, qty=qty, pack=pack, kg=vote('kg'), pg=pg, pgAbsent=False,
                    tunnel=tunnel, technicalName=name, nosRequired=required,
                    slot='', sourceBox=[max(0,(x-415*s)/width),(cy-5*s)/height,
                    min(1,(x+90*s)/width),min(1,(cy+14*s)/height)])
        if not qty or not pack:
            crop = _form_image(page,box(-410,t-5,-348,t+5),350)
            buf = BytesIO()
            crop.save(buf,format='PNG')
            item['fieldImages'] = {'qty' if not qty else 'pack':b64encode(buf.getvalue()).decode('ascii')}
        result['rows'].append(item)
    if check_names:
        notes.append('Utydelig sluttparentes. Avstem hele det foreslåtte N.O.S.-navnet mot originalen.')
    result['note'] = ' '.join(notes)
    return result


def scan(page, times=None):
    if not engine(): raise ValueError('Språkfilen resources/tessdata/eng.traineddata mangler. Pakk ut hele programmet.')
    def at(dpi):
        start=perf_counter()
        tp=page.get_textpage_ocr(full=True,dpi=dpi,tessdata=str(DATA))
        if times is not None: times['ocr'] += perf_counter()-start
        words = tp.extractWORDS()
        header = _logistra_header(words, page.rect.width, page.rect.height)
        if header:
            forms.append((words, header))
        result = parse(words, page.rect.width, page.rect.height)
        evidence.append(weight_evidence(words, page.rect.width, page.rect.height, result))
        return result
    forms = []
    evidence = []
    reads=[]
    def remember(dpi):
        result=at(dpi)
        # Consensus updates its input dictionaries. Preserve the original evidence.
        reads.append([row.copy() for row in result['rows']])
        return result
    first, second = remember(215), remember(275)
    if forms:
        remember(310)
        start=perf_counter()
        result = _logistra(page, forms)
        if times is not None: times['ocr'] += perf_counter()-start
        return result
    result=compare_reads(first,second,lambda:remember(310))
    start=perf_counter()
    recover_numbers(page,result,reads)
    verify_disputed_numbers(page, result, reads, evidence)
    if times is not None: times['ocr'] += perf_counter()-start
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

def printed_kg(text):
    """Jotun prints two decimals, with optional thousands separators."""
    match = re.fullmatch(r'(\d{1,3}(?:[.,]\d{3})*|\d+)[.,](\d{2})', text.strip(' |'))
    if not match:
        return None
    value = Decimal(re.sub('[.,]', '', match[1]) + '.' + match[2])
    return value if value > 0 else None


def weight_evidence(words, width, height, result):
    """Read only the net figure on this item's UN line and the header Total."""
    rows = result['rows']
    if not rows or result.get('layout') == 'waybill':
        return None, []
    bands = lines(words)
    totals = []
    for y, band in bands:
        if not (.27*height < y < .40*height):
            continue
        if any(w[4].strip(':').lower() == 'total' and .63*width < w[0] < .85*width for w in band):
            for cy, cells in bands:
                if 6 < cy-y < 21:
                    value = printed_kg(string([w for w in cells if .66*width < w[0] < .83*width]))
                    if value is not None:
                        totals.append(value)
    nets = []
    for i, row in enumerate(rows):
        y = row['row_y']
        stop = rows[i+1]['row_y'] if i+1 < len(rows) else height
        # Do not pick up the next package, an address or a later subtotal.
        candidates = []
        for cy, cells in bands:
            if not (5 < cy-y < 17 and cy < stop-4):
                continue
            label = string([w for w in cells if .104*width <= w[0] < .82*width])
            code = re.match(r'UN\s*(\d{4})\b', label.strip(' |'), re.I)
            if code and code[1] == row['un']:
                candidates.append(printed_kg(string([w for w in cells if w[0] >= .82*width])))
        nets.append(candidates[0] if len(candidates) == 1 else None)
    return (totals[0] if len(totals) == 1 else None), nets


def corroborated(values):
    known = [v for v in values if v is not None]
    return known[0] if len(known) >= 2 and len(set(known)) == 1 else None


def choose_gross(values, crops, net, ceiling):
    """Never invent a weight from a difference or substitute the net weight."""
    possible = sorted((v for v in values if Decimal(v) > 0
                      and (net is None or Decimal(v) >= net)
                      and (ceiling is None or Decimal(v) <= ceiling)), key=Decimal)
    if not possible:
        return ''
    # Smallest plausible gross is closest to net. When several fit, require
    # both crop resolutions to back the choice as well.
    if net is not None:
        nearest = possible[0]
        if len(possible) == 1 and nearest in crops:
            return nearest
        if crops[0] == crops[1] == nearest:
            return nearest
        return ''
    if crops[0] == crops[1] and crops[0] in possible:
        return crops[0]
    return ''


def gross_sum(rows):
    return sum((Decimal(row['kg']) for row in rows if row['kg']), Decimal(0))


def recheck_overweight(page, rows, limit, nets, checks):
    """Check all gross fields before changing any of them. Never infer kg from Total."""
    previous_checks = set(checks)
    for i, row in enumerate(rows):
        if i in checks:  # Both crops were already read during disagreement handling.
            continue
        readings = []
        for dpi in (350, 400):
            try:
                crop = number_crop(page, row['row_y'], 'kg', dpi)
                readings.append(read_number(crop, 'kg', dpi))
            except (RuntimeError, ValueError, OSError):
                readings.append('')
        checks[i] = tuple(readings)

    current = gross_sum(rows)
    change = None
    for i, row in enumerate(rows):
        first, second = checks[i]
        kg = row['kg']
        if not kg or Decimal(kg) <= 0:
            return False
        if current <= limit:
            # The normal dispute check may already have resolved the excess
            # using net and the remaining weight. Keep that decision only if
            # the field itself supports it. Never make a further reduction.
            if kg not in (first, second) or (i not in previous_checks and first != second):
                return False
            continue
        if not first or first != second:
            return False
        if first == kg:
            continue
        # A new correction requires one unambiguous row, two matching
        # field reads and independent net evidence from that same UN line.
        net = nets[i]
        candidate = printed_kg(first)
        if (change is not None or net is None or candidate is None
                or candidate < net or candidate >= Decimal(kg)):
            return False
        change = (i, first)

    if current <= limit:
        return True
    if change is None:
        return False
    i, kg = change
    if current - Decimal(rows[i]['kg']) + Decimal(kg) > limit:
        return False
    rows[i]['kg'] = kg
    rows[i].get('fieldImages', {}).pop('kg', None)
    return True


def verify_disputed_numbers(page, result, reads, evidence):
    rows = result['rows']
    if result['kind'] != 'ADR' or not rows or result.get('layout') == 'waybill':
        return
    if any(len(source) != len(rows) for source in reads):
        result.update(review=True, note='Ulikt antall varelinjer. Avstem mot originalen.')
        return
    total = corroborated(t for t, _ in evidence)
    # Non-ADR freight may be included in Total. Use it as an upper bound only.
    # On multi-line forms the individually rounded weights can exceed the
    # rounded document total by one hundredth. Never change the printed rows.
    if total is not None and len(rows) > 1:
        total += Decimal('0.01')
    initially_over = total is not None and gross_sum(rows) > total
    gross_checks = {}
    nets = []
    fixed = Decimal(0)
    for i, row in enumerate(rows):
        if row['kg'] and all(src[i]['kg'] == row['kg'] for src in reads):
            fixed += Decimal(row['kg'])
    uncertain = False
    for i, row in enumerate(rows):
        sources = [src[i] for src in reads]
        aligned = row['un'] and row['pack'] and all(
            r['un'] == row['un'] and r['pack'] == row['pack'] and abs(r['row_y']-row['row_y']) <= 2 for r in sources)
        net = corroborated(n[i] for _, n in evidence if len(n) == len(rows)) if aligned else None
        nets.append(net)
        for key in ('qty','kg'):
            values = {r[key] for r in sources if r[key]}
            conflict = len(values) >= 2
            below_net = key == 'kg' and row[key] and net is not None and Decimal(row[key]) < net
            if not conflict and not below_net:
                continue
            original = row[key]
            row[key] = ''
            crop = None
            if aligned:
                try:
                    crop = number_crop(page, row['row_y'], key, 350)
                    checks = (read_number(crop, key, 350),
                              read_number(number_crop(page, row['row_y'], key, 400), key, 400))
                    if key == 'kg':
                        gross_checks[i] = checks
                    if key == 'qty':
                        if checks[0] == checks[1] == original:
                            row[key] = original
                    elif conflict:
                        ceiling = total-fixed if total is not None else None
                        row[key] = choose_gross(values, checks, net, ceiling)
                except (RuntimeError, ValueError, OSError):
                    pass
            if row[key]:
                row.get('fieldImages', {}).pop(key, None)
                continue
            uncertain = True
            if crop is not None:
                buf = BytesIO()
                crop.save(buf, format='PNG')
                row.setdefault('fieldImages', {})[key] = b64encode(buf.getvalue()).decode('ascii')
    if uncertain:
        result['review'] = True
        result['note'] += ' Ulike tall ved OCR. Kontroller antall og bruttovekt mot originalen.'
    if total is not None and (initially_over or gross_sum(rows) > total):
        if not recheck_overweight(page, rows, total, nets, gross_checks):
            result['review'] = True
            if gross_sum(rows) > total:
                result['note'] += ' Summen av bruttovektene er høyere enn oppgitt totalvekt.'
            result['note'] += ' Kontroller bruttovektene mot originalen etter ekstra avlesning.'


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
    return first
