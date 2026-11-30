#!/usr/bin/env python3
"""Evidence-first weekly refresh. Uncertain discoveries go to review-queue.json.

Existing entries are rechecked; failures retain their last verified dates.
Public HTML only. Optional ORCID/Brave discovery adds unapproved homepage
candidates, never silently approves a namesake or claims exhaustive coverage.
"""
import argparse
import concurrent.futures
import datetime as dt
import hashlib
import io
import json
import os
import re
import time
import urllib.parse
import urllib.request
import urllib.error
from urllib.robotparser import RobotFileParser
from bs4 import BeautifulSoup
from bootstrap import DATA, ROOT, load, save, normalize, get_json
from author_identity import identity_key,personal_site_links

UA = 'TianTao-ResearchWatch/1.0'
RR = re.compile(r'\b(?:revise[\s-]*(?:and|&)[\s-]*resubmit|R\s*&\s*R)\b', re.I)
REJECT = re.compile(r'\breject[\s-]*(?:and|&)[\s-]*resubmit\b', re.I)
REVISION_HTML_SIGNAL = re.compile(r'resubmit|R(?:\s|<[^>]*>)*(?:&(?:amp;|#0*38;|#x0*26;)?)(?:\s|<[^>]*>)*R',re.I)
JOURNAL_NAMES = {'JF': 'Journal of Finance', 'JFE': 'Journal of Financial Economics',
                 'RFS': 'Review of Financial Studies', 'RF': 'Review of Finance',
                 'JFQA': 'Journal of Financial and Quantitative Analysis',
                 'MS': 'Management Science'}
POSTDOC = re.compile(r'\bpost[\s-]?(?:doc(?:toral)?|doctorate)\b|research (?:fellow|associate)', re.I)
RESEARCH_LINK = re.compile(r'\b(research|working papers?|publications?|papers?|manuscripts?)\b', re.I)
PERSONAL_SITE_LINK = re.compile(r'^(?:(?:my|personal|research|academic)\s+)(?:web\s*site|home\s*page)$',re.I)
FIELDS = {'Banking': r'bank(?:ing|s)?|financial intermediation|credit|mortgage',
          'Corporate finance': r'corporate|firm financ|capital structure|merger|acquisition',
          'Labor': r'labou?r|employment|wage|inequality|migration',
          'General interest': r'economics|macroeconom|microeconom|econometric|political economy'}
MONTHS = {name.lower(): i for i, name in enumerate(['January','February','March','April','May','June','July','August','September','October','November','December'],1)}
MONTHS.update({k[:3]:v for k,v in list(MONTHS.items())})

def clean(text):
    return re.sub(r'\s+', ' ', text.replace('\xad','').replace('\u200b','')).strip()

def parse_html(body):
    soup = BeautifulSoup(body, 'lxml')
    # Some faculty templates put their whole biography/research page inside nav.
    # These structural tags cannot be assumed to contain only navigation chrome.
    for tag in soup(['script','style','noscript']):
        tag.decompose()
    return soup

def plain(body):
    return clean(parse_html(body).get_text(' ', strip=True))

def fetch(url, timeout=20):
    # A forbidden/failed robots request does not justify guessing permission.
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname:
        raise ValueError('Only public HTTPS sources are supported')
    robots_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, '/robots.txt', '', ''))
    try:
        with urllib.request.urlopen(urllib.request.Request(robots_url, headers={'User-Agent': UA}), timeout=10) as r:
            rules = RobotFileParser()
            rules.parse(r.read(500_000).decode('utf8', 'replace').splitlines())
            if not rules.can_fetch(UA, url):
                raise PermissionError('robots disallows this source')
    except urllib.error.HTTPError as e:
        if e.code not in (404,410):
            raise
    req = urllib.request.Request(url, headers={'User-Agent':UA, 'Accept':'text/html,application/pdf'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(8_000_001)
        if len(raw) > 8_000_000:
            raise ValueError('Source too large')
        if 'pdf' in r.headers.get('Content-Type','') or raw[:4] == b'%PDF':
            from pypdf import PdfReader
            return '\n'.join(p.extract_text() or '' for p in PdfReader(io.BytesIO(raw)).pages)
        return raw.decode(r.headers.get_content_charset() or 'utf8', 'replace')

def journal_pattern(code):
    """Match public journal names/aliases, independently of our storage code."""
    name=JOURNAL_NAMES[code]
    # Styling spans and PDF extraction can split words and abbreviations.
    letters=r'\s*'.join(re.escape(ch)for ch in name if ch!=' ')
    letters=letters.replace(r'a\s*n\s*d',r'(?:a\s*n\s*d|&)')
    aliases=[re.escape(code)]
    if code=='RF':aliases.append(r'R\s*o\s*F')
    return r'\b(?:(?:the\s+)?'+letters+r'|'+'|'.join(aliases)+r')\b'

JOURNAL_PATTERNS={code:re.compile(journal_pattern(code),re.I)for code in JOURNAL_NAMES}

def journal_in(text):
    matches=[]
    for key,name in JOURNAL_NAMES.items():
        match=JOURNAL_PATTERNS[key].search(text)
        if match:matches.append((match.start(),-len(name),key))
    return min(matches)[2] if matches else None

def revision_journal(text, decision):
    """Bind a journal to the decision clause, not an earlier grant/award credit."""
    after=text[decision.end():decision.end()+130]
    if re.match(r'^[\s,;:().-]*(?:at\s+)?(?:the\s+)?Review\s+of\s+Corporate\s+Finance\s+Studies\b',after,re.I):
        return None
    journal=journal_in(after)
    if journal:return journal
    before=text[max(0,decision.start()-130):decision.start()]
    matches=[(m.end(),code) for code,pattern in JOURNAL_PATTERNS.items() for m in pattern.finditer(before)]
    return max(matches)[1] if matches else None

def homepage_coverage(universe, homes, corpus):
    """Count linked author name groups without multiplying namesakes by affiliation."""
    names={normalize(a['name']) for a in universe if a.get('name')}
    eligible_dois={work['doi'] for work in corpus['works']}
    linked={key for a in homes if a.get('approved') and a.get('url')
            and a.get('eligibility') and a['eligibility'].get('doi') in eligible_dois
            for key in homepage_name_keys(a)}
    count=len(names & linked)
    return {'linked_authors':count,'author_rows':len(names),
            'percent':round(100*count/len(names),2) if names else 0,
            'basis':'Provisional normalized author name groups. Profile-only links and unreadable sources are separately flagged in the author audit; namesakes remain possible.'}

def finance_top5_homepage_coverage(universe, homes, corpus):
    """Report author coverage for the five finance journals, excluding MS-only authors."""
    journals={'JF','JFE','RFS','JFQA','RF'}
    names={normalize(a['name']) for a in universe if a.get('name')
           and any(p.get('journal') in journals for p in a.get('publications',[]))}
    eligible_dois={work['doi'] for work in corpus['works'] if work.get('journal') in journals}
    linked={key for a in homes if a.get('approved') and a.get('url')
            and a.get('eligibility') and a['eligibility'].get('doi') in eligible_dois
            for key in homepage_name_keys(a)}
    count=len(names & linked)
    return {'linked_authors':count,'author_rows':len(names),
            'percent':round(100*count/len(names),2) if names else 0,
            'basis':'Normalized author name groups with publications in JF, JFE, RFS, JFQA or RF; homepage eligibility must match a publication in those journals.'}

def homepage_name_keys(home):
    """Count only saved, supported aliases; search nickname hints are not aliases."""
    return {normalize(home['name'])}|set(home.get('name_keys',[]))|set(home.get('conference_name_keys',[]))|{normalize(n)for n in home.get('name_aliases',[])}

def eligibility_indexes(universe,conference_authors):
    """Index immutable saved cohorts once for the full weekly scan."""
    publication_index={};conference_index={}
    for row in universe:
        for key in {normalize(row['name']),identity_key(row['name'])}:
            publication_index.setdefault(key,[]).append(row)
    for row in conference_authors:
        for key in set(row.get('name_keys',[]))|{normalize(row['name']),identity_key(row['name'])}:
            conference_index.setdefault(key,[]).append(row)
    return publication_index,conference_index

def author_eligibility(author, universe, conference_authors,indexes=None):
    """Keep conference-only authors eligible without inventing publication DOIs."""
    name=normalize(author['name'])
    aliases=set(author.get('conference_name_keys',[]))|set(author.get('name_keys',[]))|{name,identity_key(author['name'])}
    aliases|={identity_key(n) for n in author.get('name_aliases',[])}
    publication_index,conference_index=indexes if indexes is not None else eligibility_indexes(universe,conference_authors)
    matches={id(a):a for key in aliases for a in publication_index.get(key,[])}.values()
    pubs=[p for a in matches for p in a.get('publications',[])]
    conference_matches={id(a):a for key in aliases for a in conference_index.get(key,[])}.values()
    candidates=[c for a in conference_matches for c in a.get('conferences',[]) if c.get('paper_title')]
    conference=author.get('conference_eligibility')
    if not conference or not conference.get('paper_title'):
        conference=min(candidates,key=lambda c:(c['year'],c['conference'])) if candidates else None
    proven=set(author.get('publication_doi_hits',[]))
    verified=[p for p in pubs if p.get('doi')in proven]
    prior=author.get('eligibility')or{}
    preserved=next((p for p in pubs if p.get('doi')==prior.get('doi')),None)
    publication=preserved or (min(verified,key=lambda p:p['published']) if verified else (min(pubs,key=lambda p:p['published']) if pubs else None))
    if author.get('eligibility_status')=='conference_verified' and not author.get('eligibility'):
        publication=None
    return publication,conference

def ms_author_ledger(universe, homes, state, today):
    """Account for every recent MS author name, including unresolved sites."""
    grouped={}
    for author in universe:
        publications=[p for p in author['publications'] if p['journal']=='MS']
        if not publications:
            continue
        key=normalize(author['name'])
        row=grouped.setdefault(key,{'name':author['name'],'ms_publication_dois':set()})
        if row['name'].isupper() and not author['name'].isupper():
            row['name']=author['name']
        row['ms_publication_dois'].update(p['doi'] for p in publications)
    linked={normalize(a['name']):a for a in homes if a.get('approved') and a.get('url')}
    searched=set(state.get('ms_search_done',[]))
    rows=[]
    for key,row in sorted(grouped.items()):
        home=linked.get(key)
        status=('profile_linked' if home and home.get('identity_method') else 'verified' if home else 'unresolved')
        rows.append({'name_key':key,'name':row['name'],
                     'ms_publication_dois':sorted(row['ms_publication_dois']),
                     'homepage_url':home['url'] if home else '',
                     'homepage_type':home.get('site_type','') if home else '',
                     'identity_evidence_url':home.get('identity_evidence_url','') if home else '',
                     'homepage_status':status,
                     'identity_method':home.get('identity_method','publication or affiliation match') if home else '',
                     'search_attempted_on':state.get('ms_search_checked_on','') if key in searched else '',
                     'last_scanned':home.get('last_scanned','') if home else '',
                     'scan_status':home.get('scan_status','') if home else ''})
    verified=sum(r['homepage_status']=='verified' for r in rows)
    profile_linked=sum(r['homepage_status']=='profile_linked' for r in rows)
    scanned=sum(bool(r['last_scanned']==today) for r in rows)
    return {'window':'rolling five years','checked_on':today,'authors':rows}, {
        'author_name_groups':len(rows),'verified_homepages':verified,
        'profile_linked_homepages':profile_linked,
        'linked_homepages':verified+profile_linked,
        'homepage_percent':round(100*(verified+profile_linked)/len(rows),2) if rows else 0,
        'searched_by_name':sum(bool(r['search_attempted_on']) for r in rows),
        'homepages_scanned_this_run':scanned,
        'basis':'Normalized author name groups from MS publications. Publication/affiliation matches and profile-only links are reported separately; namesakes remain provisional.'}

def research_links(body, base_url):
    """Follow research tabs and explicitly identified personal-site links."""
    base=urllib.parse.urlsplit(base_url)
    base_parts=[part for part in base.path.split('/') if part]
    candidates=[(-2,url)for url in personal_site_links(body,base_url)if url.startswith('https://')]
    for anchor in parse_html(body).find_all('a',href=True):
        try:
            url=urllib.parse.urljoin(base_url,anchor['href']).split('#')[0]
            parts=urllib.parse.urlsplit(url)
        except ValueError:
            continue
        label=clean(anchor.get_text(' ',strip=True))
        personal=bool(PERSONAL_SITE_LINK.fullmatch(label))
        if parts.scheme!='https' or (parts.hostname!=base.hostname and not personal):
            continue
        if base.hostname=='sites.google.com' and len(base_parts)>=2 and not personal:
            if [part for part in parts.path.split('/') if part][:2]!=base_parts[:2]:
                continue
        if re.search(r'\.(?:pdf|docx?|pptx?|xlsx?)(?:$|\?)',parts.path,re.I):
            continue
        if personal or RESEARCH_LINK.search(label) or RESEARCH_LINK.search(parts.path.replace('-',' ')):
            if url.rstrip('/')!=base_url.split('#')[0].rstrip('/'):
                candidates.append((-1 if personal else 0 if RESEARCH_LINK.search(label) else 1,url))
    return list(dict.fromkeys(url for _,url in sorted(set(candidates))))[:3]

def citation_title(text, decision_pattern=RR):
    """Read a single explicit author/year citation without requiring a paper link."""
    decision=decision_pattern.search(text)
    if not decision or len(decision_pattern.findall(text))!=1 or len(text)>800:
        return ''
    prefix=text[:decision.start()].strip()
    citation=re.search(r'\(\s*(?:19|20)\d\s*\d\s*\)\s*:\s*(.+)$',prefix)
    dated_title=re.match(r'(.+?)\s*\((?:19|20)\d{2}\)\s+(?:joint\s+)?with\s+\S',prefix)
    title=(citation.group(1) if citation else dated_title.group(1) if dated_title else '').rstrip(' .,(;:')
    return title if 12<=len(title)<=240 and not journal_in(title) else ''

def extend_personal_research_pages(author_links, results):
    """An institution's explicit external personal site can have research tabs."""
    extended={home:list(links) for home,links in author_links.items()}
    for home,links in author_links.items():
        for url in links:
            if urllib.parse.urlsplit(url).hostname==urllib.parse.urlsplit(home).hostname:continue
            body,error=results.get(url,('','not attempted'))
            if not error:extended[home].extend(research_links(body,url))
        extended[home]=list(dict.fromkeys(extended[home]))
    return extended

def rr_blocks(body, url, *, include_reject=False):
    """Only a title and status within a bounded paper block become a candidate."""
    if not REVISION_HTML_SIGNAL.search(body):return []
    soup = parse_html(body)
    decision_pattern=re.compile('(?:'+RR.pattern+')|(?:'+REJECT.pattern+')',re.I) if include_reject else RR
    blocks = []
    for tag in soup.find_all(['li','article','p','div','h2','h3','h4','h5']):
        if tag.name in ('li','article','p','div'):
            txt = clean(tag.get_text(' ',strip=True))
            # Google Sites puts the title and status in separate adjacent lists.
            # Only bridge a title-bearing list item to its immediate status list.
            if not decision_pattern.search(txt) and tag.name=='li' and tag.find('a',href=True):
                following=tag.find_next_sibling()
                if following is None and tag.parent.name in ('ol','ul'):
                    following=tag.parent.find_next_sibling()
                if following is not None:
                    extra=clean(following.get_text(' ',strip=True))
                    new_title=following.find(['h2','h3','h4']) or any(len(clean(a.get_text(' ',strip=True)))>20 and not journal_in(a.get_text(' ',strip=True)) for a in following.find_all('a',href=True))
                    if decision_pattern.search(extra) and len(extra)<=600 and journal_in(extra) and not new_title:
                        txt=clean(txt+' '+extra)
            if len(txt) > 1600:
                continue
            if tag.name in ('p','div'):
                # A containing page/section cannot borrow a title from another
                # paper. These formats enter review only with one explicit
                # title link and a single decision in a bounded record.
                paper_links=[a for a in tag.find_all('a',href=True)
                             if re.search(r'\.pdf(?:$|\?)|ssrn\.com|/papers?/',a['href'],re.I)
                             and 12<=len(clean(a.get_text(' ',strip=True)))<=240]
                plain_title=citation_title(txt,decision_pattern) if tag.name=='p' and not paper_links else ''
                if (len(paper_links)!=1 and not plain_title) or len(decision_pattern.findall(txt))!=1:
                    continue
        else:
            pieces = [tag.get_text(' ',strip=True)]
            for sib in tag.next_siblings:
                if getattr(sib, 'name', None) in ('h1','h2','h3','h4','h5'):
                    break
                pieces.append(sib.get_text(' ',strip=True) if hasattr(sib,'get_text') else str(sib))
                if len(' '.join(pieces)) > 1600:
                    break
            txt = clean(' '.join(pieces))[:1600]
        if not decision_pattern.search(txt) or (REJECT.search(txt) and not include_reject):
            continue
        journal = revision_journal(txt,decision_pattern.search(txt))
        if not journal:
            continue
        anchor = tag.find('a', href=True)
        heading = tag if tag.name.startswith('h') else tag.find(['h2','h3','h4','h5'])
        if tag.name in ('p','div'):anchor=paper_links[0] if paper_links else None
        # Coauthor anchors often precede the title/status within a heading's
        # containing block; the heading supplies the paper title.
        title = clean((heading or anchor).get_text(' ',strip=True)) if (heading or anchor) else ''
        if not title and tag.name in ('p','li'):
            title=citation_title(txt,decision_pattern)
        title = re.sub(r'\s*\((?:joint\s+)?with\b.*$','',title,flags=re.I).strip(' \"“”.,;:')
        if heading:
            exact=next((a for a in heading.find_all('a',href=True) if normalize(a.get_text(' ',strip=True))==normalize(title)),None)
            anchor=exact
        title = re.sub(r'^\d+[.)]?\s*','',title)
        if any(normalize(title) in {normalize(name),normalize('The '+name)} for name in JOURNAL_NAMES.values()):
            continue
        if not title or not (12 <= len(title) <= 240) or RR.search(title) or re.match(r'^(?:https?://|doi:|10\.\d{4,9}/|with\b|joint with|working papers$|publications$|research papers$|selected research$|download paper$|most recent version$)',title,re.I):
            continue
        try:link = urllib.parse.urljoin(url,anchor['href']) if anchor else ''
        except ValueError:link=''
        if not link.startswith('https://'):
            link = ''
        candidate={'title':title,'journal':journal,'paper_url':link,'evidence_url':url,
                   'evidence_excerpt':decision_pattern.search(txt).group(0) + ', ' + JOURNAL_NAMES[journal]}
        if include_reject:candidate['status']='Reject & Resubmit' if REJECT.search(txt) else 'R&R'
        blocks.append(candidate)
    return list({normalize(x['title'])+x['journal']:x for x in blocks}.values())

def listed_homepages(homes, watchlist):
    """Limit weekly author scans to the saved roster, including known aliases."""
    allowed={normalize(row['name']) for row in watchlist}
    allowed|={key for row in watchlist for key in row.get('name_keys',[])}
    source_urls={};legacy_names=set()
    for row in watchlist:
        names=set(row.get('name_keys',[]))|{normalize(row['name'])}
        if 'homepage_url'not in row:
            legacy_names|=names
            continue
        urls={url.rstrip('/')for url in [row.get('homepage_url','')]+row.get('alternate_urls',[])if url}
        for name in names:source_urls.setdefault(name,set()).update(urls)
    selected=[home for home in homes if normalize(home['name'])in allowed and
              (normalize(home['name'])in legacy_names or home.get('url','').rstrip('/')in source_urls.get(normalize(home['name']),set()))]
    known={(normalize(home['name']),home.get('url','').rstrip('/')) for home in selected if home.get('approved')}
    for row in watchlist:
        url=row.get('homepage_url','')
        if not url:continue
        key=(normalize(row['name']),url.rstrip('/'))
        names=set(row.get('name_keys',[]))|{normalize(row['name'])}
        if any((name,url.rstrip('/')) in known for name in names):continue
        prior=next((home for home in selected if normalize(home['name']) in names and home.get('approved')),None)
        seed=prior or {'name':row['name'],'approved':True,
                       'approved_on':row.get('homepage_linked_on',''),
                       'eligibility':None}
        selected.append({**seed,'url':url,'identity_evidence_url':row.get('identity_evidence_url',url),
                         'identity_method':row.get('identity_method','preferred author webpage in the fixed watchlist'),
                         'name_keys':row.get('name_keys',[]),'name_aliases':row.get('name_aliases',[]),
                           'site_type':row.get('homepage_type',seed.get('site_type','')),
                           'publication_doi_hits':row.get('publication_doi_hits',[]),
                         'conference_name_keys':sorted(names)})
        known.add((normalize(seed['name']),url.rstrip('/')))
    return selected

def matching_revision(candidates, paper):
    """Only a decision extracted from this exact bounded title/journal record."""
    return next((candidate for candidate in candidates
                 if revision_title_key(candidate['title']) in {revision_title_key(t) for t in [paper['title']]+paper.get('title_aliases',[])}
                 and candidate['journal']==paper['journal']),None)

def revision_title_key(title):
    """Ignore explicit link labels and citation numbering, never title words."""
    title=re.sub(r'^\s*\[\s*\d+\s*\]\s*[\"“]?','',title)
    title=re.sub(r'\[\s*(?:SSRN|Slides?|PDF|Paper|Download|Online appendix)\s*\]','',title,flags=re.I)
    return normalize(title)

def find_paper_block(body, title, titles):
    # Bound the excerpt at the next known paper; journal/status on a neighbouring
    # paper must never be attributed to this one.
    text = plain(body)
    target = re.search(re.escape(clean(title)).replace(r'\ ',r'\s+'), text, re.I)
    if not target:
        return ''
    tail = text[target.end():target.end()+800]
    stop = len(tail)
    for other in titles:
        if normalize(other) == normalize(title):
            continue
        m = re.search(re.escape(clean(other)), tail, re.I)
        if m:
            stop = min(stop,m.start())
    return tail[:stop]

def extract_deadline(text):
    # Dates need an application-deadline label: never mistake start dates for one.
    label = re.search(r'(?:application deadline|closing date|deadline(?: for applications)?|apply (?:now )?(?:by|until)|applications? (?:must be (?:received|submitted)|can be submitted) (?:by|until))\s*:?\s*(.{0,100})', clean(text), re.I)
    if not label:
        return ''
    part = label.group(1)
    numeric = re.search(r'\b(\d{1,2})[./](\d{1,2})[./](20\d{2})\b',part)
    if numeric:
        d,m,y=map(int,numeric.groups())
        try: return dt.date(y,m,d).isoformat()
        except ValueError: return ''
    word = re.search(r'\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\s*,?\s*(20\d{2})\b',part)
    if word:
        d,m,y=word.groups()
        try: return dt.date(int(y),MONTHS[m.lower()],int(d)).isoformat()
        except (ValueError,KeyError): return ''
    word = re.search(r'\b([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?\s*,?\s*(20\d{2})\b',part)
    if word:
        m,d,y=word.groups()
        try: return dt.date(int(y),MONTHS[m.lower()],int(d)).isoformat()
        except (ValueError,KeyError): return ''
    return ''

def job_status(job, text, today):
    if job.get('deadline') and job['deadline'] < today:
        return 'closed'
    # Explicit closure only, not general careers text mentioning closed vacancies.
    if re.search(r'(?:this (?:position|vacancy|call) (?:is|has been) (?:now )?closed|no longer accepting applications|position has been filled)',text,re.I):
        return 'closed'
    if not POSTDOC.search(text):
        return 'needs recheck'
    if job.get('source_type') == 'LinkedIn':
        return 'needs official confirmation'
    return 'open' if job.get('deadline') else 'deadline unknown'

def safe_get(url):
    try:
        return url, fetch(url), ''
    except Exception as e:
        return url, '', type(e).__name__

def discover_homepages(universe, already, limit, state, covered_names=None):
    candidates=[]
    covered_names=set(covered_names or [])
    priority=lambda a:(normalize(a['name']) in covered_names,
                       not any(p['journal']=='MS' for p in a['publications']),
                       normalize(a['name']))
    eligible=sorted((a for a in universe if a.get('orcid') and a['orcid'] not in state.get('orcid_done',[])),key=priority)
    done=state.setdefault('orcid_done',[])
    for author in eligible[:limit]:
        try:
            record=get_json('https://pub.orcid.org/v3.0/'+author['orcid']+'/researcher-urls')
            done.append(author['orcid'])
            for row in record.get('researcher-url',[]):
                url=row.get('url',{}).get('value','')
                if url.startswith('https://') and not re.search(r'(scholar.google|scopus|linkedin|twitter|x.com/|researchgate|ssrn)',url) and url not in already:
                    candidates.append({'kind':'homepage','name':author['name'],'url':url,'orcid':author['orcid'],
                                       'publication_doi':author['publications'][0]['doi'],'review':'Verify that this homepage belongs to the author of the indexed publication.'})
        except Exception:
            # Do not mark API failures done; retry on a later run.
            pass
    # Optional search accelerates discovery for authors without ORCID. No secret
    # is required to use the known-source crawler or Crossref bibliography.
    key=os.getenv('BRAVE_SEARCH_API_KEY')
    if key:
        name_done=state.setdefault('search_done',[])
        authors=sorted((a for a in universe if normalize(a['name']) not in name_done),key=priority)
        for a in authors[:limit]:
            try:
                q=a['name']+' finance research personal website '+(' '.join(a['affiliations'])[:100])
                url='https://api.search.brave.com/res/v1/web/search?'+urllib.parse.urlencode({'q':q,'count':3})
                req=urllib.request.Request(url,headers={'X-Subscription-Token':key,'Accept':'application/json'})
                with urllib.request.urlopen(req,timeout=20) as r:
                    results=json.load(r).get('web',{}).get('results',[])
                name_done.append(normalize(a['name']))
                for hit in results:
                    if hit['url'].startswith('https://') and hit['url'] not in already:
                        candidates.append({'kind':'homepage','name':a['name'],'url':hit['url'],
                                           'publication_doi':a['publications'][0]['doi'],'review':'Publication-level identity approval required.'})
            except Exception:
                pass
    return candidates

def merge_review_queue(rows):
    """Preserve an individual review unless the paper's decision/journal changes."""
    result={}
    for row in rows:
        key=row['kind']+'|'+row.get('url',row.get('evidence_url',''))+'|'+normalize(row.get('title',row.get('name','')))
        prior=result.get(key,{})
        same_decision=(prior.get('journal')==row.get('journal') and prior.get('status','R&R')==row.get('status','R&R'))
        if prior.get('review_decision') and same_decision and not row.get('review_decision'):
            review={k:v for k,v in prior.items() if k in ['review_decision','reviewed_on','review','public_id','publication_doi']}
            row={**row,**review}
        result[key]=row
    return list(result.values())

def reconcile_paper_link(paper, candidate, queue, today):
    """A different parsed anchor cannot silently replace a reviewed paper link."""
    proposed=candidate.get('paper_url','')
    current=paper.get('paper_url','')
    if not proposed or proposed==current:return
    if not current:
        paper['paper_url']=proposed
        return
    queue.append({'kind':'paper_link','title':paper['title'],'url':paper['evidence_url'],
                  'public_id':paper['id'],'proposed_url':proposed,'retained_url':current,
                  'discovered_on':today,
                  'review':'Verify paper identity before replacing an existing paper URL; a neighbouring or coauthor anchor is insufficient.'})

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--as-of',default=dt.date.today().isoformat())
    parser.add_argument('--discover-limit',type=int,default=30)
    parser.add_argument('--skip-feeds',action='store_true')
    parser.add_argument('--skip-postdocs',action='store_true',help='Do not fetch or update retired vacancy sources, school feeds or postdoc exports')
    parser.add_argument('--skip-discovery',action='store_true')
    parser.add_argument('--fixed-author-list',action='store_true')
    args=parser.parse_args();today=args.as_of
    corpus=load('corpus.json',{'works':[],'journals':{}})
    universe=load('author-universe.json',{'authors':[]})['authors']
    conference_authors=load('conference-authors.json',{'authors':[]})['authors']
    eligibility=eligibility_indexes(universe,conference_authors)
    rr=load('rr.json',{'items':[]});jobs=load('postdocs.json',{'items':[]})
    homes=load('homepages.json',{'authors':[]})['authors'];schools=load('schools.json',{'schools':[]})
    if args.fixed_author_list:
        watchlist=load('author-watchlist.json',{})
        if not watchlist.get('authors'):raise RuntimeError('The fixed author watchlist is missing or empty')
        homes=listed_homepages(homes,watchlist['authors'])
    state=load('discovery-state.json',{})
    queue=load('review-queue.json',{'items':[]})['items']
    urls={a['url'] for a in homes if a.get('approved')}
    if not args.skip_postdocs:
        urls|={j['source_url'] for j in jobs['items']}
    urls|={p['evidence_url'] for p in rr['items'] if p.get('evidence_url','').startswith('https://')
           and p.get('journal') in JOURNAL_NAMES}
    if not args.skip_feeds and not args.skip_postdocs:
        urls|={s['career_url'] for s in schools['schools']}
    results={}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        for url,body,error in pool.map(safe_get,sorted(urls)):
            results[url]=(body,error)
    report={'attempted_on':today,'sources':[],'postdoc_refresh_enabled':not args.skip_postdocs}
    for url,(body,error) in results.items():
        report['sources'].append({'url':url,'result':'failed' if error else 'fetched','error':error})
    author_links={}
    for author in homes:
        if not author.get('approved'):
            continue
        body,error=results.get(author['url'],('','not attempted'))
        if not error:
            try:
                author_links[author['url']]=research_links(body,author['url'])
            except Exception:
                author_links[author['url']]=[]
    linked_urls={url for links in author_links.values() for url in links if url not in results}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for url,body,error in pool.map(safe_get,sorted(linked_urls)):
            results[url]=(body,error)
            report['sources'].append({'url':url,'result':'failed' if error else 'fetched','error':error})
    author_links=extend_personal_research_pages(author_links,results)
    personal_tabs={url for links in author_links.values() for url in links if url not in results}
    linked_urls|=personal_tabs
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for url,body,error in pool.map(safe_get,sorted(personal_tabs)):
            results[url]=(body,error)
            report['sources'].append({'url':url,'result':'failed' if error else 'fetched','error':error})
    verified_names=set();page_candidates={}
    for author in homes:
        publication,conference=author_eligibility(author,universe,conference_authors,eligibility)
        if not author.get('approved') or not (publication or conference):
            continue
        author['eligibility']=publication
        if conference:author['conference_eligibility']=conference
        home_body,home_error=results.get(author['url'],('','not attempted'))
        author['last_attempted']=today;author['scan_status']='failed' if home_error else 'scanned'
        if not home_error:
            author['last_scanned']=today;verified_names.add(normalize(author['name']))
        author_pages=set([author['url']]+author_links.get(author['url'],[]))
        author_pages|={p['evidence_url'] for p in rr['items'] if p.get('journal') in JOURNAL_NAMES
                       and normalize(p.get('source_author',''))==normalize(author['name'])
                       and p.get('evidence_url','').startswith('https://')}
        existing={normalize(p['title'])+p['journal'] for p in rr['items']}
        for page_url in author_pages:
            body,error=results.get(page_url,('','not attempted'))
            if error:
                continue
            if page_url not in page_candidates:page_candidates[page_url]=rr_blocks(body,page_url,include_reject=True)
            for candidate in page_candidates[page_url]:
                if normalize(candidate['title'])+candidate['journal'] not in existing:
                    queue.append(dict(candidate,kind='paper',source_author=author['name'],discovered_on=today,
                                      review='Confirm title, authors, strict revise-and-resubmit wording and no newer publication/acceptance.'))
        for paper in rr['items']:
            if paper.get('evidence_url') not in author_pages:
                continue
            if paper['status'] in ['Accepted','Published'] or paper['journal'] not in JOURNAL_NAMES:
                # Extended-journal reports and acceptance evidence are reconciled
                # by the reference/research layer, not the tracked-journal matcher.
                continue
            if publication:paper['eligibility']={**publication,'author':author['name']}
            elif conference:
                paper['eligibility']=None
                paper['conference_eligibility']={**conference,'author':author['name']}
                paper['eligibility_status']='conference_verified'
            body,error=results.get(paper['evidence_url'],('','not attempted'))
            if error:
                paper['last_attempted']=today
                continue
            evidence=matching_revision(page_candidates.get(paper['evidence_url'],[]),paper)
            if evidence:
                paper['last_verified']=today;paper['status']=evidence['status']
                paper['evidence_excerpt']=evidence['evidence_excerpt']
                paper['verification_status']='primary_confirmed'
                reconcile_paper_link(paper,evidence,queue,today)
            else:
                paper['verification_status']='needs_recheck' if paper.get('last_verified') else 'reference_only'
                paper['verification']='Previously reported status; latest primary parsing incomplete'
    for job in ([] if args.skip_postdocs else jobs['items']):
        if 'econjobmarket.org' in job['source_url'] or 'openpostdoc.org' in job['source_url']:
            # A listing-page date belongs to a specific card, never to all jobs.
            # These records are updated by the structured provider adapter.
            continue
        body,error=results.get(job['source_url'],('','not attempted'))
        job['last_attempted']=today
        if job.get('deadline') and job['deadline']<today:
            job['status']='closed'
        elif not error:
            text=plain(body)
            # The title must occur in the page to exclude redirected generic hubs.
            identity_text=re.sub(r'\b[fmdx](?:\s*/\s*[fmdx]){1,2}\b','',text,flags=re.I)
            if normalize(job['title']) not in normalize(identity_text):
                job['status']='closed' if job.get('status')=='closed' else 'needs recheck'
                continue
            deadline=extract_deadline(text)
            if deadline:job['deadline']=deadline
            job['status']=job_status(job,text,today);job['last_verified']=today
    for school in schools['schools']:
        if args.skip_feeds or args.skip_postdocs:
            continue
        body,error=results.get(school['career_url'],('','not attempted'))
        school['feed_status']='failed' if error else 'fetched (limited HTML scan)'
        school['last_attempted']=today
        if error:continue
        school['last_fetched']=today
        for a in parse_html(body).find_all('a',href=True):
            title=clean(a.get_text(' ',strip=True))
            if POSTDOC.search(title):
                url=urllib.parse.urljoin(school['career_url'],a['href'])
                if url.startswith('https://') and url not in {j['source_url'] for j in jobs['items']}:
                    queue.append({'kind':'vacancy','title':title,'institution':school['name'],
                                  'url':url,'rank':school['rank'],'discovered_on':today,
                                  'review':'Verify field, employer, Europe location, deadline, postdoctoral qualification and application status.'})
    if not args.skip_discovery and not args.fixed_author_list:
        queue.extend(discover_homepages(universe,{a['url'] for a in homes},args.discover_limit,state,
                                          {normalize(a['name']) for a in homes if a.get('approved')}))
    # Keep stable historical identities; retain failed-source evidence dates.
    queue=merge_review_queue(queue)
    save('rr.json',rr);save('homepages.json',{'authors':homes})
    if not args.skip_postdocs:
        save('postdocs.json',jobs);save('schools.json',schools)
    save('discovery-state.json',state)
    save('review-queue.json',{'updated_on':today,'items':queue});save('run-report.json',report)
    names={normalize(a['name']) for a in universe}
    prior_meta=load('meta.json',{})
    meta={**prior_meta,'last_run':prior_meta.get('last_run',today) if args.skip_postdocs else today,'rr_last_run':today,'publication_window_start':corpus.get('window_start',''),
          'publication_window_end':corpus.get('window_end',''),'articles':len(corpus['works']),
          'author_name_groups':len(names),'author_identity_records':len(universe),
          'approved_homepages':homepage_coverage(universe,homes,corpus)['linked_authors'],
          'homepages_scanned_this_run':len(verified_names),'journals':corpus['journals'],
          'research_pages_scanned_this_run':sum(not results[url][1] for url in linked_urls),
          'schools':len(schools['schools']),
          'feeds_fetched':sum(s['feed_status'].startswith('fetched') for s in schools['schools']),
          'review_queue':len(queue),'schedule':'Weekly on Mondays (GitHub Actions; activation requires repository deployment)',
          'coverage_note':'Homepage coverage is partial. Name/affiliation identities are provisional. A fetched career feed is not an exhaustive vacancy search.',
          'linkedin_note':'Public LinkedIn evidence only. Automated LinkedIn crawling may be blocked; no signed-in or complete LinkedIn coverage is claimed.'}
    meta['author_homepage_coverage']=homepage_coverage(universe,homes,corpus)
    meta['rr_counts_by_journal']={code:sum(p.get('source_scope')=='top5' and p['status']=='R&R' and p['journal']==code for p in rr['items']) for code in JOURNAL_NAMES}
    if args.fixed_author_list:meta['author_update_mode']='fixed saved author watchlist; conference additions only on user request'
    meta['finance_top5_author_homepage_coverage']=finance_top5_homepage_coverage(universe,homes,corpus)
    ms_ledger,meta['ms_author_audit']=ms_author_ledger(universe,homes,state,today)
    save('ms-author-ledger.json',ms_ledger)
    save('meta.json',meta)
    public=ROOT/'public'/'watchlists';public.mkdir(parents=True,exist_ok=True)
    for name in (['rr','meta'] if args.skip_postdocs else ['rr','postdocs','meta','schools']):
        (public/(name+'.json')).write_text((DATA/(name+'.json')).read_text(encoding='utf-8'),encoding='utf-8')
    for name in (['rr'] if args.skip_postdocs else ['rr','postdocs']):
        save('history/'+today+'-'+name+'.json',load(name+'.json',{}))
    print(json.dumps({k:meta[k] for k in ['articles','author_name_groups','approved_homepages','homepages_scanned_this_run','feeds_fetched','review_queue']}))

if __name__=='__main__':main()
