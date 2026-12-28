from collections import defaultdict
from decimal import Decimal
from functools import lru_cache
from datetime import date
from io import BytesIO
from pathlib import Path
import re
import sqlite3
import textwrap
from zipfile import ZipFile

from lxml import etree as ET
from openpyxl import load_workbook

from settings import BASE, PRIVATE, RESOURCES, PROFILE
SHEETS=PROFILE['sheets']
ZONES={int(k):v for k,v in PROFILE['zones'].items()}
NS='{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
DB=PRIVATE/'data'/'ruter.sqlite3'

def import_routes(source):
    wb=load_workbook(source,read_only=True,data_only=True)
    try:
        rows=iter(wb.active.values)
        header=[str(x).strip().lower() for x in next(rows,())]
        if not {'post_nr','lastesone_nr'}<=set(header):
            raise ValueError('Kolonnene post_nr og lastesone_nr må finnes.')
        lookup={}
        for n,row in enumerate(rows,2):
            if all(v is None for v in row): continue
            post=str(row[header.index('post_nr')]).strip()
            zone=str(row[header.index('lastesone_nr')]).strip()
            if not re.fullmatch(r'\d{1,4}',post) or not zone.isdigit():
                raise ValueError(f'Ugyldig postnummer eller sone på rad {n}.')
            post=post.zfill(4)
            if lookup.setdefault(post,int(zone))!=int(zone):
                raise ValueError(f'Motstridende soner for {post}.')
        if not lookup: raise ValueError('Postnummerlisten er tom.')
    finally: wb.close()
    DB.parent.mkdir(exist_ok=True)
    with sqlite3.connect(DB) as con:
        con.execute('CREATE TABLE IF NOT EXISTS routes(post TEXT PRIMARY KEY, zone INTEGER NOT NULL)')
        con.execute('DELETE FROM routes')
        con.executemany('INSERT INTO routes VALUES (?,?)',lookup.items())
    return len(lookup)

def destinations():
    with sqlite3.connect(DB) as con:
        return [row[0] for row in con.execute('SELECT name FROM destinations ORDER BY rowid')]

def markings(cells):
    adr,_=lookups()
    labels=set()
    missing=set()
    for n in range(3,13):
        un=cells.get(f'C{n}')
        if un is None: continue
        name,label=adr.get(un,('',''))[:2]
        if not name or not str(label or '').strip(): missing.add(f'UN {un:04d}')
        if str(label or '').strip(): labels.add(str(label).strip())
        if 'miljøfarlig' in str(name).casefold(): labels.add('Miljøfarlig')
    return {'marks':sorted(labels),'missing':sorted(missing)}

def zones():
    with sqlite3.connect(DB) as con:
        return dict(con.execute('SELECT zone,sheet FROM zones'))

def routes():
    with sqlite3.connect(DB) as con:
        return dict(con.execute("SELECT post,COALESCE(sheet,'') FROM routes LEFT JOIN zones USING(zone)"))

@lru_cache(maxsize=1)
def lookups():
    workbook=load_workbook(RESOURCES/'mal.xlsx',read_only=True,data_only=True)
    values=[]
    try:
        for sheet in ('Adr-Rid-2021 tilpasset','Materiell'):
            table={}
            for row in workbook[sheet].iter_rows(min_row=2,values_only=True):
                table.setdefault(row[0],row[1:])
            values.append(table)
    finally:
        workbook.close()
    return values

def point_factor(group):
    return {1:50,2:3}.get(group,1)

def sheet_points(cells):
    return sum((cells[f'J{n}'] * point_factor(cells.get(f'H{n}'))
                for n in range(3,13) if f'J{n}' in cells),Decimal(0))

def cache_formulas(root,cells):
    adr,units=lookups()
    cached={'I18':units.get(cells['L18'],('',))[0],
            'L21':(date.today()-date(1899,12,30)).days}
    for n in range(3,13):
        un=cells.get(f'C{n}')
        if un is None: continue
        name,label=adr.get(un,('',''))[:2]
        factor=point_factor(cells.get(f'H{n}'))
        points=cells[f'J{n}']*factor
        cached.update({f'D{n}':name,f'F{n}':label,f'K{n}':str(factor),f'L{n}':points})
    cached['L16']=sheet_points(cells)
    for ref,value in cached.items():
        cell=root.find(f".//{NS}sheetData/{NS}row/{NS}c[@r='{ref}']")
        if cell is None or cell.find(NS+'f') is None:
            raise ValueError('Mangler forventet formel i '+ref)
        if ref=='L21':
            day=date.today()
            cell.find(NS+'f').text=f'DATE({day.year},{day.month},{day.day})'
        cell.set('t','str' if isinstance(value,str) else 'n')
        node=cell.find(NS+'v')
        if node is None: node=ET.SubElement(cell,NS+'v')
        node.text=str(value) if value is not None else ''

def sheet_cells(pages,containers,sender,available=None):
    if not sender.strip(): raise ValueError('Skriv inn avsender.')
    if available is None: available=destinations()
    groups=defaultdict(dict)
    for page in pages:
        if page.get('excluded'): continue
        if not page.get('approved'): raise ValueError('Kontroller og godkjenn hver side.')
        sheet=page.get('dest','')
        if sheet in ('Lokalt','Uten varelinjer'): continue
        if page.get('review') and not page.get('reviewed'):
            raise ValueError('Avstem linjene mot originalen på side '+str(page.get('n','')))
        if not str(page.get('post','')).strip() or not str(page.get('land','')).strip():
            raise ValueError('Mottakerland og postnummer mangler.')
        if sheet not in available or not page['rows']: raise ValueError('Velg ark og registrer varelinjer.')
        if not str(containers.get(sheet,'')).strip(): raise ValueError(f'Mangler container for {sheet}.')
        for row in page['rows']:
            q,pack,un,pg,tun,kg,slot=(str(row.get(k,'')).strip() for k in ('qty','pack','un','pg','tunnel','kg','slot'))
            if not re.fullmatch(r'[1-9]\d*',q) or not re.fullmatch(r'\d{4}',un) or not pack:
                raise ValueError('Kontroller antall, UN-nummer og emballasje.')
            if not pg and not row.get('pgAbsent'):
                raise ValueError('Velg emballasjegruppe eller bekreft Ingen.')
            if not tun: raise ValueError('Fyll inn tunnelkode eller –.')
            if pg not in ('','1','2','3') or not re.fullmatch(r'(?:[A-E](?:/[A-E])?|[-–])?',tun.upper()):
                raise ValueError('Kontroller emballasjegruppe og tunnelkode.')
            kg=kg.replace(',','.')
            if not re.fullmatch(r'\d+(?:\.\d+)?',kg) or Decimal(kg)<=0:
                raise ValueError('Bruttovekt må være et positivt tall.')
            if slot and (not slot.isdigit() or not 3<=int(slot)<=12): raise ValueError('Velg rad 3–12.')
            name=' '.join(str(row.get('technicalName') or '').split())
            if (row.get('nosRequired') or un in ('3077','3082')) and not name:
                raise ValueError(f'UN {un}: Kjemisk/teknisk navn mangler. Avstem mot originalen.')
            if (row.get('technicalNameReview') or re.search(r'\bMW\b|[<>≤≥]',name,re.I)) and row.get('technicalNameVerified') is not True:
                raise ValueError(f'UN {un}: Kontroller kjemisk/teknisk navn og sammenligningstegn mot originalen.')
            # Different technical names must be separate rows.
            key=(un,pack.casefold(),pg,tun.upper().replace('–','-'),name)
            g=groups[sheet].setdefault(key,dict(q=0,kg=Decimal(0),pack=pack,slot=None))
            if slot and g['slot'] not in (None,int(slot)): raise ValueError(f'{sheet}: like linjer har forskjellige valgte rader.')
            if slot: g['slot']=int(slot)
            g['q']+=int(q)
            g['kg']+=Decimal(kg)
    writes={}
    for sheet in available:
        container=str(containers.get(sheet,'')).strip()
        if not container and sheet not in groups: continue
        cells={'L18':int(container) if re.fullmatch(r'[1-9]\d{0,13}',container) else container,'I22':sender.strip()}
        used=[g['slot'] for g in groups[sheet].values() if g['slot']]
        if len(set(used))!=len(used) or len(groups[sheet])>10:
            raise ValueError(f'{sheet}: radene 3–12 må ha plass til alle grupper uten overlapp.')
        free=iter(n for n in range(3,13) if n not in used)
        for (un,_,pg,tun,name),g in groups[sheet].items():
            n=g['slot'] or next(free)
            for col,val in zip('ABCHIJ',(g['q'],g['pack'],int(un),int(pg) if pg else '',tun,g['kg'])):
                cells[col+str(n)]=val
            if name: cells['E'+str(n)]=name
        writes[sheet]=cells
    return writes

def expanded_template(extra,removed):
    from copy import deepcopy
    from uuid import uuid4
    path=RESOURCES/'mal.xlsx'
    if not extra and not removed: return path
    out=BytesIO()
    with ZipFile(path) as src, ZipFile(out,'w') as dst:
        wb,rels,ct=(ET.fromstring(src.read(k)) for k in ('xl/workbook.xml','xl/_rels/workbook.xml.rels','[Content_Types].xml'))
        tabs=wb.find(NS+'sheets')
        rid='{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
        dn=wb.find(NS+'definedNames')
        for i,name in enumerate(extra,17):
            sheet=deepcopy(tabs[5])
            sheet.set('name',name)
            sheet.set('sheetId',str(100+i))
            sheet.set(rid,'rIdExtra'+str(i))
            tabs.append(sheet)
            rel=deepcopy(next(r for r in rels if r.get('Id')=='rId6'))
            rel.set('Id',sheet.get(rid));rel.set('Target',f'worksheets/sheet{i}.xml');rels.append(rel)
            for n in list(dn):
                if n.get('localSheetId')=='5':
                    node=deepcopy(n);node.set('localSheetId',str(len(tabs)-1))
                    node.text=n.text.replace(SHEETS[0]+'!',"'"+name.replace("'","''")+"'!")
                    dn.append(node)
            ws=ET.fromstring(src.read('xl/worksheets/sheet6.xml'))
            for node in ws.iter():
                for attr in node.attrib:
                    if attr.endswith('}uid'): node.set(attr,'{'+str(uuid4()).upper()+'}')
            def part(old,new,data):
                dst.writestr(new,data)
                for t in list(ct):
                    if t.get('PartName')=='/'+old:
                        c=deepcopy(t);c.set('PartName','/'+new);ct.append(c);break
            part('xl/worksheets/sheet6.xml',f'xl/worksheets/sheet{i}.xml',ET.tostring(ws))
            links=ET.fromstring(src.read('xl/worksheets/_rels/sheet6.xml.rels'))
            for link in links:
                if not link.get('Type').endswith(('/drawing','/vmlDrawing')): continue
                old=link.get('Target').split('/')[-1]
                new=f'custom{i}'+old
                link.set('Target','../drawings/'+new)
                part('xl/drawings/'+old,'xl/drawings/'+new,src.read('xl/drawings/'+old))
                dr='xl/drawings/_rels/'
                if dr+old+'.rels' in src.namelist(): dst.writestr(dr+new+'.rels',src.read(dr+old+'.rels'))
            dst.writestr(f'xl/worksheets/_rels/sheet{i}.xml.rels',ET.tostring(links))
        omitted_parts=set()
        original=list(tabs)
        deleted={i for i,t in enumerate(original) if t.get('name') in removed}
        for i in deleted:
            tab=original[i]
            relation=next(r for r in rels if r.get('Id')==tab.get(rid))
            path='xl/'+relation.get('Target')
            omitted_parts.update([path,path.replace('worksheets/','worksheets/_rels/')+'.rels'])
            rels.remove(relation)
            tabs.remove(tab)
        if deleted:
            for n in list(dn):
                idx=n.get('localSheetId')
                if idx is None: continue
                idx=int(idx)
                if idx in deleted: dn.remove(n)
                else: n.set('localSheetId',str(idx-sum(i<idx for i in deleted)))
            for r in list(rels):
                if r.get('Type').endswith('/calcChain'):
                    omitted_parts.add('xl/'+r.get('Target'));rels.remove(r)
            for t in list(ct):
                if t.get('PartName','').lstrip('/') in omitted_parts: ct.remove(t)
            visible=next((i for i,t in enumerate(tabs) if t.get('state','visible')=='visible'),None)
            if visible is None: visible=0;tabs[0].set('state','visible')
            for view in wb.iter(NS+'workbookView'):
                view.set('activeTab',str(visible));view.set('firstSheet','0')
        replacements={'xl/workbook.xml':wb,'xl/_rels/workbook.xml.rels':rels,'[Content_Types].xml':ct}
        for info in src.infolist():
            if info.filename in omitted_parts: continue
            dst.writestr(info,ET.tostring(replacements[info.filename]) if info.filename in replacements else src.read(info))
    out.seek(0)
    return out

def generate(pages,containers,sender,available=None):
    if available is None: available=destinations()
    sheets=sheet_cells(pages,containers,sender,available)
    writes={f'xl/worksheets/sheet{i}.xml':sheets[s] for i,s in enumerate(SHEETS,6) if s in sheets}
    extra=[name for name in available if name not in SHEETS]
    for i,name in enumerate(extra,17):
        writes[f'xl/worksheets/sheet{i}.xml']={**sheets.get(name,{}),'J21':name}
    out=BytesIO()
    with ZipFile(expanded_template(extra,set(SHEETS)-set(available))) as src, ZipFile(out,'w') as dst:
        for info in src.infolist():
            data=src.read(info)
            if info.filename in writes:
                root=ET.fromstring(data)
                for ref,val in writes[info.filename].items():
                    cell=root.find(f".//{NS}sheetData/{NS}row/{NS}c[@r='{ref}']")
                    if cell is None: raise ValueError('Malen mangler celle '+ref)
                    for child in list(cell): cell.remove(child)
                    cell.attrib.pop('t',None)
                    if isinstance(val,str):
                        if val:
                            cell.set('t','inlineStr')
                            ET.SubElement(ET.SubElement(cell,NS+'is'),NS+'t').text=val
                            # The template wraps technical names, but its goods rows
                            # have fixed 24pt heights. Expand long names without
                            # changing the template's column widths or print settings.
                            if re.fullmatch(r'E(?:[3-9]|1[0-2])',ref):
                                line_count=len(textwrap.wrap(val,width=34))
                                if line_count>2:
                                    parent=cell.getparent()
                                    height=max(float(parent.get('ht','24')),min(409,13*line_count+2))
                                    parent.set('ht',str(height))
                                    parent.set('customHeight','1')
                    else: ET.SubElement(cell,NS+'v').text=str(val)
                if 'L18' in writes[info.filename]: cache_formulas(root,writes[info.filename])
                data=ET.tostring(root,encoding='UTF-8',xml_declaration=True)
            elif info.filename=='xl/workbook.xml':
                root=ET.fromstring(data)
                calc=root.find(NS+'calcPr')
                if calc is not None: calc.attrib.update({'calcMode':'auto','fullCalcOnLoad':'1','forceFullCalc':'1'})
                data=ET.tostring(root,encoding='UTF-8',xml_declaration=True)
            dst.writestr(info,data)
    return out.getvalue()
