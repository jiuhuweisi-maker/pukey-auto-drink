#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 vaagame 攻略原始 HTML 中提取 <article> 正文，保留结构与图片说明。"""
import re, sys, html
from html.parser import HTMLParser

BLOCK = {'p','h1','h2','h3','h4','h5','h6','li','tr','div','section','blockquote','figcaption','br'}
SKIP = {'script','style','nav','svg'}

class Extract(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.skip = 0
        self.buf = []
        self.list_depth = 0
        self.tag_stack = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if tag in ('h1','h2','h3','h4'):
            self.flush()
            lvl = int(tag[1])
            self.out.append('\n' + '#'*lvl + ' ')
        elif tag == 'li':
            self.flush()
            self.list_depth += 1
            self.out.append('\n- ')
        elif tag == 'img':
            alt = a.get('alt','')
            src = a.get('src','') or a.get('data-src','')
            if alt:
                self.flush()
                self.out.append('\n[图: %s]' % alt.strip())
        elif tag == 'br':
            self.flush()
            self.out.append('\n')
        elif tag == 'td':
            self.out.append(' | ')

    def handle_endtag(self, tag):
        if tag in SKIP:
            if self.skip:
                self.skip -= 1
            return
        if self.skip:
            return
        if tag in ('h1','h2','h3','h4','p','li','tr','blockquote','figcaption','div','section'):
            self.flush()
            if tag == 'li':
                self.list_depth = max(0, self.list_depth-1)
            self.out.append('\n')

    def handle_data(self, data):
        if self.skip:
            return
        t = data.strip()
        if t:
            self.buf.append(t)

    def flush(self):
        if self.buf:
            self.out.append(' '.join(self.buf))
            self.buf = []

    def text(self):
        self.flush()
        s = ''.join(self.out)
        s = re.sub(r'\n{3,}', '\n\n', s)
        s = re.sub(r'[ \t]{2,}', ' ', s)
        return s.strip()

def extract(path):
    raw = open(path, encoding='utf-8').read()
    i = raw.find('<article')
    j = raw.find('</article>', i)
    if i < 0 or j < 0:
        return '[NO ARTICLE FOUND]'
    seg = raw[i:j]
    p = Extract()
    p.feed(seg)
    return p.text()

if __name__ == '__main__':
    for k in sys.argv[1:]:
        txt = extract('raw_%s.html' % k)
        open('text_%s.md' % k, 'w', encoding='utf-8').write(txt)
        print(k, 'chars', len(txt), '-> text_%s.md' % k)
