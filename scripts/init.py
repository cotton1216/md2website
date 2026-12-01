#!/usr/bin/env python3
"""
把 Markdown 项目初始化为静态文档站（不删除、不覆盖源 Markdown 内容）。

用法:
    python3 init.py <md源目录> [--out <输出目录>] [--title 标题] [--chapters]

行为:
  - 扫描源目录结构，识别章节目录（含 .md 的目录）
  - 复制 Markdown 与图片资源到输出目录 docs/ 下，源目录只读
  - 生成 .vitepress/config.mjs（含 Vue 语法转义规则）、首页、主题、部署脚本
  - 输出目录已存在则拒绝执行（避免覆盖）

--chapters: 按章节目录生成导航（默认自动判断：顶层子目录都含 md 时视为章节）
"""
import argparse
import datetime
import json
import os
import re
import shutil
import sys

IMG_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico'}
VIDEO_EXTS = {'.mp4', '.webm', '.mov', '.m4v', '.mkv'}
SKIP_DIRS = {'node_modules', '.git', '.vitepress', 'dist', 'build', '.cache', '__pycache__'}
SKIP_FILES = {'.DS_Store'}

META_FILE = '.md2website.json'
REGISTRY_DIR = os.path.join(os.path.expanduser('~'), '.md2website')
REGISTRY_FILE = os.path.join(REGISTRY_DIR, 'sites.json')
# --force 重建时清理的生成物；部署配置、依赖与其他用户文件一律保留
GENERATED_ITEMS = ('docs', 'package.json', '.gitignore', 'DEPLOY.md', 'deploy.sh')


def posix(p):
    """把路径统一成 POSIX 分隔符，用作 URL / 相对路径键。"""
    return p.replace(os.sep, '/')


def _now():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def register_site(out, meta):
    """登记到 ~/.md2website/sites.json，供 sites.py / update.py 查找"""
    try:
        os.makedirs(REGISTRY_DIR, exist_ok=True)
        data = {'version': 1, 'sites': []}
        if os.path.isfile(REGISTRY_FILE):
            try:
                with open(REGISTRY_FILE, encoding='utf-8') as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict) and isinstance(loaded.get('sites'), list):
                    data = loaded
            except (OSError, ValueError):
                pass
        entry = {'path': out, **meta}
        data['sites'] = [s for s in data['sites'] if s.get('path') != out] + [entry]
        with open(REGISTRY_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write('\n')
    except OSError as e:
        print(f'  ! 站点登记失败（不影响站点生成）：{e}', file=sys.stderr)


def write_meta(out, src, title, site_name, base, role=None):
    """写入站点元数据，记录源目录；更新站点时据此重新生成"""
    path = os.path.join(out, META_FILE)
    old = {}
    if os.path.isfile(path):
        try:
            with open(path, encoding='utf-8') as f:
                old = json.load(f)
        except (OSError, ValueError):
            old = {}
    meta = {
        'name': site_name,
        'title': title,
        'source': src,
        'base': base,
        'created_at': old.get('created_at') or _now(),
        'updated_at': _now(),
    }
    if role:
        meta['role'] = role
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
        f.write('\n')
    register_site(out, meta)
    return meta

# ---------------------------------------------------------------- 结构扫描

def find_md_dirs(root):
    """返回 (章节目录列表, 根目录直放md?)。章节目录 = 含 .md 的直接子目录。"""
    chapters = []
    root_md = []
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if os.path.isdir(p):
            if name in SKIP_DIRS or name.startswith('.'):
                continue
            has_md = any(f.lower().endswith(('.md', '.markdown'))
                         for f in os.listdir(p)
                         if os.path.isfile(os.path.join(p, f)))
            if has_md:
                chapters.append(name)
        elif name.lower().endswith(('.md', '.markdown')):
            root_md.append(name)
    return chapters, root_md


def pick_main_md(dirpath):
    """目录内主文档：同名 md > index.md > README.md > 唯一/第一个 md"""
    mds = sorted(f for f in os.listdir(dirpath)
                 if f.lower().endswith(('.md', '.markdown'))
                 and os.path.isfile(os.path.join(dirpath, f)))
    if not mds:
        return None
    dirname = os.path.basename(dirpath)
    for fn in mds:
        if os.path.splitext(fn)[0] == dirname:
            return fn
    for prefer in ('index.md', 'README.md'):
        for fn in mds:
            if fn.lower() == prefer.lower():
                return fn
    return mds[0]


def build_dir_tree(dirpath, slug, relpath=''):
    """递归生成目录的侧边栏树，返回 items 列表（支持多级子目录）。"""
    mds = sorted(f for f in os.listdir(dirpath)
                 if f.lower().endswith(('.md', '.markdown'))
                 and os.path.isfile(os.path.join(dirpath, f)))
    subdirs = sorted(d for d in os.listdir(dirpath)
                     if os.path.isdir(os.path.join(dirpath, d))
                     and d not in SKIP_DIRS and not d.startswith('.'))
    main = pick_main_md(dirpath)
    items = []

    for fn in mds:
        title = os.path.splitext(fn)[0]
        if fn == main:
            link = f"/{slug}/" if relpath == '' else f"/{slug}/{relpath}/"
        else:
            base = f"/{slug}" if relpath == '' else f"/{slug}/{relpath}"
            link = f"{base}/{os.path.splitext(fn)[0]}"
        items.append({"text": title, "link": link})

    for d in subdirs:
        sub_rel = f"{relpath}/{d}" if relpath else d
        sub_items = build_dir_tree(os.path.join(dirpath, d), slug, sub_rel)
        if sub_items:
            items.append({"text": d, "collapsed": True, "items": sub_items})

    return items


def build_chapter_url_map(src_dir, slug, src_root):
    """章节内每个源 md 的「源相对路径(POSIX) → 站点 URL」映射（递归）。"""
    m = {}
    for dirpath, dirnames, filenames in os.walk(src_dir):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith('.')]
        relp = os.path.relpath(dirpath, src_dir)
        main = pick_main_md(dirpath)
        for fn in filenames:
            if not fn.lower().endswith(('.md', '.markdown')):
                continue
            if fn == main:
                url = f"/{slug}/" if relp == '.' else f"/{slug}/{relp}/"
            else:
                base = f"/{slug}" if relp == '.' else f"/{slug}/{relp}"
                url = f"{base}/{os.path.splitext(fn)[0]}"
            src_rel = posix(os.path.relpath(os.path.join(dirpath, fn), src_root))
            m[src_rel] = url
    return m


def rewrite_md_links(text, src_file_dir, url_map):
    """把正文里指向源 .md 的链接改写为站点 URL（保留锚点，忽略外链/非 md）。

    优先按「源相对路径」精确解析；解析不到时，仅当该文件名在映射里全局唯一
    时才按文件名兜底匹配（避免同名文件互相指错）。返回 (新文本, 改写数)。
    """
    if not url_map:
        return text, 0
    link_re = re.compile(r'\]\(([^)]+)\)')
    by_name = {}
    for k, u in url_map.items():
        by_name.setdefault(os.path.basename(k), []).append(u)
    changed = 0

    def repl(m):
        nonlocal changed
        target = m.group(1).strip()
        anchor = ''
        if '#' in target:
            target, anchor = target.split('#', 1)
            anchor = '#' + anchor
        if '://' in target or target.startswith('//') or not target.lower().endswith(('.md', '.markdown')):
            return m.group(0)
        resolved = posix(os.path.normpath(os.path.join(src_file_dir, target)))
        url = url_map.get(resolved)
        if url is None:
            cands = by_name.get(os.path.basename(target), [])
            if len(cands) == 1:
                url = cands[0]
        if url:
            changed += 1
            return f']({url}{anchor})'
        return m.group(0)

    return link_re.sub(repl, text), changed


def slugify(name, used):
    """目录名 → URL slug（保留中文，去掉不安全字符）"""
    s = re.sub(r'[\\/:*?"<>|\s]+', '-', name).strip('-')
    s = re.sub(r'-{2,}', '-', s)
    if not s:
        s = 'page'
    base, n = s, 2
    while s in used:
        s = f'{base}-{n}'
        n += 1
    used.add(s)
    return s


GROUP_FILE = 'groups.json'


def read_groups(src):
    """读取源目录下的 groups.json 分组配置（可选，用于按学段/主题分组侧边栏）。

    格式:
      { "groups": [ {"name": "初中", "chapters": ["冲刺有回音", ...]}, ... ] }

    返回 [{"name", "chapters"}]；文件不存在或解析失败返回 None。
    """
    path = os.path.join(src, GROUP_FILE)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f'  ! groups.json 读取失败（忽略分组）：{e}', file=sys.stderr)
        return None
    groups = data.get('groups') if isinstance(data, dict) else None
    if not isinstance(groups, list) or not groups:
        return None
    result = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        name = str(g.get('name', '')).strip()
        chaps = g.get('chapters')
        if not name or not isinstance(chaps, list):
            continue
        result.append({'name': name, 'chapters': [str(c) for c in chaps]})
    return result or None


def ordered_chapters(chapters, groups):
    """章节显示顺序：分组内按配置顺序、组按配置顺序，未分组章节按默认顺序排在最后。"""
    if not groups:
        return list(chapters)
    chapter_set = set(chapters)
    ordered, seen = [], set()
    for g in groups:
        for name in g['chapters']:
            if name in chapter_set and name not in seen:
                ordered.append(name)
                seen.add(name)
    for name in chapters:
        if name not in seen:
            ordered.append(name)
    return ordered


def to_sidebar_item(entry):
    """把章节导航条目（带 type 标记）转成 VitePress 侧边栏条目形式。"""
    if entry.get('type') == 'group':
        return {'text': entry['text'], 'collapsed': True, 'items': entry['items']}
    return {'text': entry['text'], 'link': entry['link']}


def first_leaf_link(entry):
    """取一个（可能嵌套的）导航条目里第一篇文档的链接。"""
    if 'items' in entry:
        for it in entry['items']:
            if 'link' in it:
                return it['link']
            if 'items' in it:
                link = first_leaf_link(it)
                if link:
                    return link
    return entry.get('link')


def to_ascii_slug(title, fallback='md2website'):
    """标题 → ASCII 标识名：英文/数字保留，中文转拼音全拼（依赖 pypinyin，缺失则回退）。"""
    if not title:
        return fallback
    if not re.search(r'[\u4e00-\u9fff]', title):
        s = re.sub(r'[^a-z0-9-]+', '-', title.lower()).strip('-')
        return s or fallback
    try:
        from pypinyin import lazy_pinyin
        s = ''.join(lazy_pinyin(title))
        s = re.sub(r'[^a-z0-9]+', '', s.lower())
        if s:
            return s
    except ImportError:
        pass
    s = re.sub(r'[^a-z0-9-]+', '-', title.lower()).strip('-')
    return s or fallback


_R_SPECIAL = re.compile(r'[\s~`!@#$%^&*()\-_+=[\]{}|\\;:"\'“”‘’<>,.?/]+')
_R_COMBINING = re.compile(r'[\u0300-\u036F]')
_R_CONTROL = re.compile(r'[\u0000-\u001f]')


def heading_slug(text):
    """标题 → VitePress 锚点 id（与 @mdit-vue/shared 的 slugify 一致）。"""
    import unicodedata
    s = unicodedata.normalize('NFKD', text)
    s = _R_COMBINING.sub('', s)
    s = _R_CONTROL.sub('', s)
    s = _R_SPECIAL.sub('-', s)
    s = re.sub(r'-{2,}', '-', s)
    s = re.sub(r'^-+|-+$', '', s)
    s = re.sub(r'^(\d)', r'_\1', s)
    return s.lower()


def extract_headings(md_path, levels=(1, 2, 3, 4, 5, 6)):
    """解析 md 标题，返回 [{level, text, anchor}]；锚点做全局去重，与 VitePress 一致。"""
    try:
        with open(md_path, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return []
    headings = []
    used = {}
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith('```'):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r'^(#{1,6})\s+(.*)$', line)
        if not m:
            continue
        level = len(m.group(1))
        if level not in levels:
            continue
        title = re.sub(r'[`*_~]', '', m.group(2).strip())
        anchor = heading_slug(title)
        if anchor in used:
            used[anchor] += 1
            anchor = f'{anchor}-{used[anchor]}'
        else:
            used[anchor] = 0
        headings.append({'level': level, 'text': title, 'anchor': anchor})
    return headings


def build_single_sidebar(headings, base_url):
    """单文件站点：h2/h3 构成章节导航。h2 有 h3 子项时为分组，否则为链接。"""
    items = []
    cur = None
    for h in headings:
        if h['level'] == 2:
            cur = {"text": h['text'], "anchor": h['anchor'], "items": []}
            items.append(cur)
        elif h['level'] == 3:
            if cur is None:
                cur = {"text": "章节", "anchor": None, "items": []}
                items.append(cur)
            cur["items"].append({"text": h['text'], "link": f"{base_url}#{h['anchor']}"})
    result = []
    for g in items:
        if g["items"]:
            result.append({"text": g["text"], "collapsed": False, "items": g["items"]})
        elif g.get("anchor"):
            result.append({"text": g["text"], "link": f"{base_url}#{g['anchor']}"})
    return result


def make_favicon_svg(title):
    """根据站点标题生成首字符 favicon SVG（品牌色渐变 + 居中首字符）。"""
    import html
    char = ''
    s = (title or '').strip()
    if s:
        first = s[0]
        if re.search(r'[\u4e00-\u9fff]', first):
            char = first
        elif first.isascii() and first.isalpha():
            char = first.upper()
        else:
            char = first
    char = char or 'M'
    esc = html.escape(char)
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#0891b2"/>
      <stop offset="0.55" stop-color="#6d5ef0"/>
      <stop offset="1" stop-color="#a855f7"/>
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="14" fill="url(#g)"/>
  <text x="32" y="43" font-size="30" fill="#ffffff" text-anchor="middle" font-family="system-ui, sans-serif" font-weight="600">{esc}</text>
</svg>
'''


# ---------------------------------------------------------------- 代码模板

CONFIG_TMPL = '''import { defineConfig } from 'vitepress'
import { markDeadLinks } from './dead-links.mjs'

const base = `${(process.env.VP_BASE || '@@BASE@@').replace(/\\/+$/, '')}/`

// 章节导航：新增章节时在此追加一条即可
const chapters = [
@@CHAPTER_ITEMS@@
]

export default defineConfig({
  lang: 'zh-CN',
  title: '@@TITLE@@',
  description: '@@DESC@@',
  head: [
    ['link', { rel: 'icon', href: `${base}favicon.svg` }]
  ],
  // base 优先取环境变量 VP_BASE（子模块挂门户时由 deploy.sh 注入），否则用生成时的值
  base,
  cleanUrls: true,
  // 死链由两阶段构建标记，其他编译错误仍由 VitePress 正常抛出。
  ignoreDeadLinks: true,

  markdown: {
    lineNumbers: true,
    theme: { light: 'github-light', dark: 'github-dark' },
    config(md) {
      markDeadLinks(md, base)
      // mermaid 代码块：保留源码到 <pre class="mermaid">，由客户端 mermaid 渲染成 SVG
      const fence = md.renderer.rules.fence.bind(md.renderer.rules);
      md.renderer.rules.fence = (tokens, idx, options, env, self) => {
        const token = tokens[idx];
        if (token.info.trim() === 'mermaid') {
          return `<pre class="mermaid">${md.utils.escapeHtml(token.content)}</pre>`;
        }
        return fence(tokens, idx, options, env, self);
      };
      // 正文中的 <https://...>、<占位符>、双花括号 会被 Vue 编译器误判为标签/插值，
      // 在 Vue 解析前把它们安全转成普通文本或链接。
      md.core.ruler.after('inline', 'escape_vue_syntax', (state) => {
        for (const token of state.tokens) {
          if (token.type !== 'inline' || !token.children) continue
          for (const child of token.children) {
            if (child.type === 'html_inline') {
              const raw = child.content
              // <https://...> / <mailto:...> → 可点击链接
              if (/^<(?:https?:\\/\\/|mailto:|ftp:\\/\\/)/i.test(raw) && raw.length > 2) {
                const inner = raw.slice(1, -1)
                child.type = 'link'
                child.tag = 'a'
                child.attrs = [['href', inner]]
                child.markup = 'autolink'
                child.content = ''
                child.children = [{ type: 'text', content: inner, level: 0 }]
              } else if (/^<[A-Za-z][\\w.\\-]*(?::[\\w.\\-]+)?>/.test(raw)) {
                child.type = 'text'
                child.markup = ''
              }
            } else if (child.type === 'text' && child.content.includes('{')) {
              child.content = child.content
                .replace(/\\{\\{/g, '&#123;&#123;')
                .replace(/\\}\\}/g, '&#125;&#125;')
            }
          }
        }
      })
    }
  },

  themeConfig: {
    outline: @@OUTLINE@@,
    nav: [
      { text: '首页', link: '/' },
      { text: '文档', link: '@@FIRST@@' },
    ],
    portal: process.env.PORTAL_URL ? { url: process.env.PORTAL_URL } : {},
    sidebar: [
      {
        text: '目录',
        items: @@SIDEBAR_ITEMS@@
      }
    ],
    search: {
      provider: 'local',
      options: {
        translations: {
          button: { buttonText: '搜索', buttonAriaLabel: '搜索文档' },
          modal: {
            noResultsText: '没有找到结果',
            resetButtonTitle: '清除',
            footer: { selectText: '选择', navigateText: '切换', closeText: '关闭' }
          }
        }
      }
    },
    docFooter: { prev: '上一篇', next: '下一篇' },
    outlineTitle: '本页章节',
    returnToTopLabel: '回到顶部',
    sidebarMenuLabel: '目录',
    darkModeSwitchLabel: '主题',
    lastUpdated: false
  }
})
'''


THEME_INDEX = r'''import { h, onMounted, watch, nextTick } from 'vue'
import DefaultTheme from 'vitepress/theme'
import { useRoute } from 'vitepress'
import PortalNav from './PortalNav.vue'
import SidebarToggle from './SidebarToggle.vue'
import FloatingNav from './FloatingNav.vue'
import SidebarBack from './SidebarBack.vue'
import { createModuleCatalog, moduleCatalogKey } from './moduleCatalog.mjs'
import mermaid from 'mermaid'
import './custom.css'

// 初始化 mermaid（客户端渲染 <pre class="mermaid"> 里的源码）
mermaid.initialize({ startOnLoad: false, securityLevel: 'loose' })

// 渲染 mermaid 图
async function renderMermaid() {
  const els = document.querySelectorAll('pre.mermaid')
  for (const el of els) {
    if (el.dataset.processed) continue
    el.dataset.processed = '1'
    try {
      const id = `mermaid-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
      const { svg } = await mermaid.render(id, el.textContent)
      const div = document.createElement('div')
      div.className = 'mermaid-rendered'
      div.innerHTML = svg
      el.replaceWith(div)
    } catch (e) {
      el.dataset.processed = ''
    }
  }
}

// 图片点击放大（替代 VuePress 的 medium-zoom 插件）
function installZoom() {
  document.querySelectorAll('.vp-doc img').forEach((img) => {
    if (img.dataset.zoomBound) return
    img.dataset.zoomBound = '1'
    img.classList.add('zoomable')
    img.addEventListener('click', () => {
      const mask = document.createElement('div')
      mask.className = 'img-zoom-mask'
      const big = document.createElement('img')
      big.src = img.src
      big.alt = img.alt || ''
      mask.appendChild(big)
      document.body.appendChild(mask)
      requestAnimationFrame(() => mask.classList.add('open'))
      const close = () => {
        mask.classList.remove('open')
        setTimeout(() => mask.remove(), 180)
        document.removeEventListener('keydown', onKey)
      }
      const onKey = (e) => e.key === 'Escape' && close()
      mask.addEventListener('click', close)
      document.addEventListener('keydown', onKey)
    })
  })
}

export default {
  extends: DefaultTheme,
  Layout: () => h(DefaultTheme.Layout, null, {
    'sidebar-nav-before': () => h(SidebarBack),
    'nav-bar-content-after': () => [h(SidebarToggle), h(PortalNav)],
    'nav-screen-content-after': () => h(PortalNav, { mobile: true }),
    'layout-bottom': () => h(FloatingNav)
  }),
  enhanceApp({ app }) {
    app.provide(moduleCatalogKey, createModuleCatalog())
  },
  setup() {
    const route = useRoute()
    const run = () => nextTick(() => setTimeout(() => { installZoom(); renderMermaid() }, 60))
    onMounted(run)
    watch(() => route.path, run)
  }
}
'''

SIDEBAR_TOGGLE = r'''<script setup>
import { onMounted, ref } from 'vue'

// 目录收起状态：切换 <html> 上的 sidebar-collapsed 类，配合 custom.css 隐藏左侧目录
const STORAGE_KEY = 'md2website.sidebar-collapsed'
const collapsed = ref(false)

function apply(value) {
  document.documentElement.classList.toggle('sidebar-collapsed', value)
  try {
    localStorage.setItem(STORAGE_KEY, value ? '1' : '0')
  } catch (e) {
    // 隐私模式等场景 localStorage 可能不可用，忽略即可
  }
}

function toggle() {
  collapsed.value = !collapsed.value
  apply(collapsed.value)
}

onMounted(() => {
  let saved = false
  try {
    saved = localStorage.getItem(STORAGE_KEY) === '1'
  } catch (e) {
    saved = false
  }
  collapsed.value = saved
  apply(saved)
})
</script>

<template>
  <button
    type="button"
    class="sidebar-toggle"
    :class="{ 'is-collapsed': collapsed }"
    :title="collapsed ? '展开目录' : '收起目录'"
    :aria-label="collapsed ? '展开目录' : '收起目录'"
    @click="toggle"
  >
    <svg class="sidebar-toggle-icon" viewBox="0 0 24 24" width="15" height="15" aria-hidden="true">
      <path
        v-if="collapsed"
        d="M13 5l7 7-7 7M6 5l7 7-7 7"
        fill="none"
        stroke="currentColor"
        stroke-width="2"
        stroke-linecap="round"
        stroke-linejoin="round"
      />
      <path
        v-else
        d="M11 5l-7 7 7 7M18 5l-7 7 7 7"
        fill="none"
        stroke="currentColor"
        stroke-width="2"
        stroke-linecap="round"
        stroke-linejoin="round"
      />
    </svg>
    <span class="sidebar-toggle-text">{{ collapsed ? '展开目录' : '收起目录' }}</span>
  </button>
</template>'''

FLOATING_NAV = r'''<script setup>
import { computed, ref, watch } from 'vue'
import { useRoute, useData, withBase } from 'vitepress'
import { useSidebar } from 'vitepress/theme'

const route = useRoute()
const { site, theme } = useData()
const { sidebar, hasSidebar } = useSidebar()
const open = ref(false)

// 返回入口：门户 + 子模块首页
const portalUrl = computed(() => {
  const u = theme.value.portal && theme.value.portal.url
  return (typeof u === 'string' && u) ? u : ''
})
const homeUrl = computed(() => withBase('/'))

// 把侧边栏树展平成行，并记录每行的祖先分组（用于折叠）
function flatten(items, out, depth, ancestors, seq) {
  for (const item of items || []) {
    const children = item.items && item.items.length ? item.items : null
    if (children) {
      const key = 'g' + (seq.count++)
      out.push({ type: 'group', key, text: item.text || '', depth, ancestors: [...ancestors] })
      flatten(children, out, depth + 1, [...ancestors, key], seq)
    } else if (item.link) {
      out.push({ type: 'link', key: 'l' + (seq.count++), text: item.text || '', href: item.link, depth, ancestors: [...ancestors] })
    }
  }
}

const rows = computed(() => {
  const s = sidebar.value || []
  // 去掉最外层唯一的「目录 / 文档」包裹分组，直接展示其子项
  let top = s
  if (s.length === 1 && s[0] && s[0].items && !s[0].link) top = s[0].items
  const out = []
  flatten(top, out, 0, [], { count: 0 })
  return out
})

const visible = computed(() => hasSidebar.value && rows.value.length > 0)

const basePath = computed(() => (site.value.base || '/').replace(/\/+$/, ''))
function normalize(p) {
  let s = decodeURI(p || '').replace(/[?#].*$/, '')
  const b = basePath.value
  if (b && b !== '/' && s.startsWith(b + '/')) s = s.slice(b.length)
  s = s.replace(/(^|\/)index(\.\w+)?$/, '$1').replace(/\/+$/, '')
  return s || '/'
}
function isActive(href) {
  return !!href && normalize(route.path) === normalize(href)
}

// 默认折叠：只展开包含当前页的分组（与桌面侧边栏行为一致）
const openState = ref({})
function activeGroupKeys() {
  const keys = new Set()
  for (const r of rows.value) {
    if (r.type === 'link' && isActive(r.href)) r.ancestors.forEach((k) => keys.add(k))
  }
  return keys
}
function initOpen() {
  const active = activeGroupKeys()
  const map = {}
  for (const r of rows.value) {
    if (r.type === 'group') map[r.key] = active.has(r.key)
  }
  openState.value = map
}
watch(rows, initOpen, { immediate: true })

function isOpen(key) { return openState.value[key] !== false }
function toggleGroup(key) {
  const next = { ...openState.value }
  next[key] = next[key] === false
  openState.value = next
}

const visibleRows = computed(() =>
  rows.value.filter((r) => r.ancestors.every((k) => openState.value[k] !== false))
)

function close() { open.value = false }
function toggle() { open.value = !open.value }

watch(() => route.path, close)
</script>

<template>
  <div v-if="visible" class="md2web-nav">
    <button
      type="button"
      class="md2web-nav-fab"
      :class="{ 'is-open': open }"
      aria-label="目录"
      title="目录"
      @click="toggle"
    >
      <svg class="md2web-nav-fab-icon" viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
        <path d="M4 6h16M4 12h16M4 18h16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" />
      </svg>
      <span>目录</span>
    </button>

    <div class="md2web-nav-backdrop" :class="{ 'is-open': open }" @click="close"></div>

    <nav class="md2web-nav-sheet" :class="{ 'is-open': open }" aria-label="目录导航">
      <div class="md2web-nav-head">
        <span class="md2web-nav-title">目录</span>
        <button type="button" class="md2web-nav-close" aria-label="关闭目录" @click="close">
          <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
            <path d="M6 6l12 12M18 6L6 18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" />
          </svg>
        </button>
      </div>

      <div class="md2web-nav-back">
        <a v-if="portalUrl" :href="portalUrl" class="md2web-nav-backlink">门户</a>
        <a :href="homeUrl" class="md2web-nav-backlink">返回子模块首页</a>
      </div>

      <div class="md2web-nav-body">
        <template v-for="row in visibleRows" :key="row.key">
          <a
            v-if="row.type === 'link'"
            :href="withBase(row.href)"
            class="md2web-nav-link"
            :class="{ 'is-active': isActive(row.href) }"
            :style="{ paddingLeft: (12 + row.depth * 14) + 'px' }"
            @click="close"
          >{{ row.text }}</a>
          <button
            v-else
            type="button"
            class="md2web-nav-group"
            :class="['md2web-nav-group-d' + row.depth, { 'is-open': isOpen(row.key) }]"
            :style="{ paddingLeft: (12 + row.depth * 14) + 'px' }"
            @click="toggleGroup(row.key)"
          >
            <span class="md2web-nav-caret" aria-hidden="true">{{ isOpen(row.key) ? '▾' : '▸' }}</span>
            <span class="md2web-nav-group-text">{{ row.text }}</span>
          </button>
        </template>
      </div>
    </nav>
  </div>
</template>'''

SIDEBAR_BACK = r'''<script setup>
import { computed } from 'vue'
import { useData, withBase } from 'vitepress'

const { theme } = useData()
const portalUrl = computed(() => {
  const u = theme.value.portal && theme.value.portal.url
  return (typeof u === 'string' && u) ? u : ''
})
const homeUrl = computed(() => withBase('/'))
</script>

<template>
  <div class="sidebar-back">
    <a v-if="portalUrl" :href="portalUrl" class="sidebar-back-link">门户</a>
    <a :href="homeUrl" class="sidebar-back-link">返回子模块首页</a>
  </div>
</template>'''

# 门户首页动态子模块卡片组件（fetch modules.json.php）
# 门户主题：注册 ModuleGrid（首页卡片）+ PortalNav（顶部动态下拉导航），无侧边栏
PORTAL_THEME_INDEX = '''import { h, onMounted, watch, nextTick } from 'vue'
import DefaultTheme from 'vitepress/theme'
import { useRoute } from 'vitepress'
import ModuleGrid from './ModuleGrid.vue'
import PortalNav from './PortalNav.vue'
import { createModuleCatalog, moduleCatalogKey } from './moduleCatalog.mjs'
import mermaid from 'mermaid'
import './custom.css'

// 初始化 mermaid（客户端渲染 <pre class="mermaid"> 里的源码）
mermaid.initialize({ startOnLoad: false, securityLevel: 'loose' })

// 渲染 mermaid 图
async function renderMermaid() {
  const els = document.querySelectorAll('pre.mermaid')
  for (const el of els) {
    if (el.dataset.processed) continue
    el.dataset.processed = '1'
    try {
      const id = `mermaid-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
      const { svg } = await mermaid.render(id, el.textContent)
      const div = document.createElement('div')
      div.className = 'mermaid-rendered'
      div.innerHTML = svg
      el.replaceWith(div)
    } catch (e) {
      el.dataset.processed = ''
    }
  }
}

function installZoom() {
  document.querySelectorAll('.vp-doc img').forEach((img) => {
    if (img.dataset.zoomBound) return
    img.dataset.zoomBound = '1'
    img.classList.add('zoomable')
    img.addEventListener('click', () => {
      const mask = document.createElement('div')
      mask.className = 'img-zoom-mask'
      const big = document.createElement('img')
      big.src = img.src
      big.alt = img.alt || ''
      mask.appendChild(big)
      document.body.appendChild(mask)
      requestAnimationFrame(() => mask.classList.add('open'))
      const close = () => {
        mask.classList.remove('open')
        setTimeout(() => mask.remove(), 180)
        document.removeEventListener('keydown', onKey)
      }
      const onKey = (e) => e.key === 'Escape' && close()
      mask.addEventListener('click', close)
      document.addEventListener('keydown', onKey)
    })
  })
}

export default {
  extends: DefaultTheme,
  Layout: () => h(DefaultTheme.Layout, null, {
    'nav-bar-content-after': () => h(PortalNav),
    'nav-screen-content-after': () => h(PortalNav, { mobile: true })
  }),
  enhanceApp({ app }) {
    app.provide(moduleCatalogKey, createModuleCatalog())
    app.component('ModuleGrid', ModuleGrid)
  },
  setup() {
    const route = useRoute()
    const run = () => nextTick(() => setTimeout(() => { installZoom(); renderMermaid() }, 60))
    onMounted(run)
    watch(() => route.path, run)

  }
}
'''

PORTAL_MODULE_GRID = '''<script setup>
import { useModuleCatalog } from './moduleCatalog.mjs'

const { modules, loading, error, load } = useModuleCatalog()

const PRESET_COLORS = ['#0891b2', '#6d5ef0', '#a855f7', '#ec4899', '#f59e0b', '#10b981', '#06b6d4', '#f43f5e']

function colorFor(name) {
  let h = 0
  for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) >>> 0
  return PRESET_COLORS[h % PRESET_COLORS.length]
}

function cardStyle(m) {
  const color = m.color || colorFor(m.name)
  return { '--module-color': color, '--module-tint': color + '1f' }
}

function go(link) {
  window.location.href = link
}
</script>

<template>
  <div class="module-grid">
    <a v-for="(m, i) in modules" :key="m.name" :href="m.link" @click.prevent="go(m.link)" class="module-card" :style="cardStyle(m)">
      <span class="module-card-index" aria-hidden="true">{{ String(i + 1).padStart(2, '0') }}</span>
      <div class="module-card-title">{{ m.title }}</div>
      <div class="module-card-desc">{{ m.description }}</div>
    </a>
    <p v-if="loading" role="status">正在加载模块…</p>
    <p v-else-if="error" role="alert">模块暂时无法加载。<button type="button" @click="load">重试</button></p>
    <p v-else-if="modules.length === 0" class="module-empty">暂无模块</p>
  </div>
</template>

<style scoped>
/* 子模块卡片：每行最多 5 个，主题色边框 + 渐变背景（颜色取自 site.json，缺省按名称稳定映射） */
.module-grid {
  display: grid;
  grid-template-columns: repeat(5, 1fr);
  gap: 16px;
  margin: 8px 0 32px;
}
.module-card {
  position: relative;
  display: block;
  padding: 18px 16px 16px 20px;
  background:
    linear-gradient(135deg, var(--module-tint) 0%, transparent 62%),
    var(--campus-card-bg);
  border: 1px solid var(--module-color);
  border-radius: 6px;
  text-decoration: none;
  color: inherit;
  box-shadow: 0 1px 2px rgba(31, 42, 68, 0.04);
  transition: transform 0.2s, box-shadow 0.2s, border-color 0.2s;
}
.module-card:hover {
  transform: translateY(-2px);
  box-shadow: 0 10px 24px rgba(31, 42, 68, 0.12);
}
.module-card-index {
  position: absolute;
  top: 12px;
  right: 14px;
  font-family: var(--campus-serif);
  font-size: 12px;
  letter-spacing: 0.08em;
  color: var(--module-color);
  opacity: 0.6;
}
.module-card-title {
  font-family: var(--campus-serif);
  font-size: 16px;
  font-weight: 600;
  letter-spacing: 0.02em;
  margin-bottom: 8px;
  padding-right: 24px;
}
.module-card-desc {
  font-size: 12px;
  line-height: 1.7;
  color: var(--vp-c-text-2);
  word-break: break-all;
}
.module-empty {
  color: var(--vp-c-text-2);
}
@media (max-width: 1024px) {
  .module-grid { grid-template-columns: repeat(3, 1fr); }
}
@media (max-width: 640px) {
  .module-grid { grid-template-columns: repeat(2, 1fr); }
}
</style>
'''

# 门户顶部动态下拉导航：fetch modules.json.php 渲染模块菜单，整页跳转避免 SPA 拦截
PORTAL_NAV = r'''<script setup>
import { computed, ref } from 'vue'
import { useData, withBase } from 'vitepress'
import { useModuleCatalog } from './moduleCatalog.mjs'

defineProps({ mobile: Boolean })
const { theme } = useData()
const { modules, loading, error, load } = useModuleCatalog()
const menu = ref(null)

// 顶部直接展示的模块数上限，其余收进「全部模块」下拉
const MAX_DIRECT = 8

const portalUrl = computed(() => {
  const u = theme.value.portal?.url
  return (typeof u === 'string' && u) ? u : ''
})
const isPortal = computed(() => !portalUrl.value)

const direct = computed(() => modules.value.slice(0, MAX_DIRECT))
const overflow = computed(() => modules.value.slice(MAX_DIRECT))

function closeMenu() {
  if (menu.value) menu.value.open = false
}

function closeOutside(event) {
  if (!event.currentTarget.contains(event.relatedTarget)) closeMenu()
}

function go(link) {
  window.location.href = link
}
</script>

<template>
  <nav class="portal-nav" :class="{ 'portal-nav-mobile': mobile }" aria-label="模块导航">
    <a v-for="m in direct" :key="m.name" :href="m.link" @click.prevent="go(m.link)" class="portal-nav-trigger">{{ m.title }}</a>
    <details v-if="overflow.length" ref="menu" class="portal-nav-item" @keydown.esc="closeMenu" @focusout="closeOutside">
      <summary class="portal-nav-trigger">全部模块 <span class="portal-nav-caret" aria-hidden="true">▾</span></summary>
      <div class="portal-nav-dropdown">
      <p v-if="loading" role="status">正在加载…</p>
      <p v-else-if="error" role="alert">加载失败 <button type="button" @click="load">重试</button></p>
      <p v-else-if="overflow.length === 0">暂无模块</p>
      <a v-for="m in overflow" :key="m.name"
         :href="m.link"
         @click.prevent="go(m.link)"
         class="portal-nav-link">
        <span class="portal-nav-link-title">{{ m.title }}</span>
        <span class="portal-nav-link-desc" v-if="m.description">{{ m.description }}</span>
      </a>
      </div>
    </details>
    <a :href="isPortal ? withBase('/') : portalUrl" :target="isPortal ? '_self' : '_blank'" class="portal-nav-trigger portal-nav-home">{{ isPortal ? '首页' : '返回门户' }}</a>
  </nav>
</template>

<style scoped>
.portal-nav { display: flex; align-items: center; pointer-events: auto; }
.portal-nav-mobile { display: none; }
.portal-nav-trigger { cursor: pointer; list-style: none; }
.portal-nav-trigger::-webkit-details-marker { display: none; }
.portal-nav a:focus-visible, .portal-nav summary:focus-visible { outline: 2px solid var(--vp-c-brand-1); outline-offset: 2px; }
.portal-nav-item {
  position: relative;
  display: inline-block;
  list-style: none;
}
.portal-nav-trigger {
  padding: 8px 12px;
  text-decoration: none;
  color: var(--vp-c-text-1);
  font-size: inherit;
  display: inline-flex;
  align-items: center;
  gap: 3px;
  border-radius: 6px;
  transition: color 0.15s, background 0.15s;
}
.portal-nav-trigger:hover { color: var(--vp-c-brand-1); text-decoration: underline; text-decoration-thickness: 2px; text-underline-offset: 6px; }
.portal-nav-home { position: relative; }
@media (min-width: 768px) {
  .portal-nav-home { margin-left: 6px; padding-left: 18px; }
  .portal-nav-home::before {
    content: '';
    position: absolute;
    left: 4px;
    top: 50%;
    width: 1px;
    height: 14px;
    margin-top: -7px;
    background: var(--vp-c-divider);
  }
}
.portal-nav-caret { font-size: 10px; opacity: 0.55; }
.portal-nav-dropdown {
  position: absolute;
  top: calc(100% + 4px);
  right: 0;
  width: min(320px, calc(100vw - 48px));
  max-height: 60vh;
  overflow-y: auto;
  overscroll-behavior: contain;
  background: var(--campus-card-bg, var(--vp-c-bg));
  border: 1px solid var(--vp-c-border);
  border-top: 2px solid var(--vp-c-brand-1);
  border-radius: 4px;
  box-shadow: 0 12px 28px rgba(31, 42, 68, 0.14);
  padding: 6px 0;
  z-index: 3000;
  animation: portal-nav-fade 0.12s ease-out;
}
@keyframes portal-nav-fade {
  from { opacity: 0; transform: translateY(-4px); }
  to { opacity: 1; transform: translateY(0); }
}
.portal-nav-link {
  display: block;
  padding: 8px 16px;
  text-decoration: none;
  color: inherit;
  transition: background 0.12s, color 0.12s;
}
.portal-nav-link:hover {
  background: var(--vp-c-bg-soft);
  color: var(--vp-c-brand-1);
}
.portal-nav-link-title {
  display: block;
  font-weight: 500;
  font-size: 14px;
}
.portal-nav-link-desc {
  display: block;
  font-size: 12px;
  color: var(--vp-c-text-2);
  margin-top: 2px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
@media (max-width: 767px) {
  .portal-nav { display: none; }
  .portal-nav-mobile { display: flex; align-items: stretch; flex-direction: column; padding: 12px 0; }
  .portal-nav-item { display: block; }
  .portal-nav-trigger { min-height: 44px; white-space: normal; overflow-wrap: anywhere; }
  .portal-nav-dropdown { position: static; width: 100%; max-height: 45vh; box-shadow: none; }
}
</style>
'''

PORTAL_MODULE_CATALOG = r'''import { computed, inject, onMounted, ref } from 'vue'
import { useData, withBase } from 'vitepress'

export const moduleCatalogKey = Symbol('portal-module-catalog')

// 门户的模块清单地址：子模块通过 theme.portal.url 指向门户根，再取门户根的 modules.json.php；
// 门户自身则取当前站点的 modules.json.php。
function catalogUrl(theme) {
  const portal = theme && theme.portal
  const url = portal && typeof portal.url === 'string' ? portal.url : ''
  if (url) return url.replace(/\/+$/, '') + '/modules.json.php'
  return withBase('/modules.json.php')
}

export function createModuleCatalog() {
  const modules = ref([])
  const loading = ref(true)
  const error = ref(false)
  let pending

  async function load(url) {
    if (pending) return pending
    loading.value = true
    error.value = false
    pending = (async () => {
      try {
        const response = await fetch(url)
        if (!response.ok) throw new Error('模块清单请求失败')
        const data = await response.json()
        if (!Array.isArray(data)) throw new Error('模块清单格式错误')
        const names = new Set()
        modules.value = data.filter((item) => {
          if (!item || typeof item.name !== 'string' || typeof item.title !== 'string' || typeof item.link !== 'string') return false
          if (names.has(item.name) || !/^(?:https?:\/\/|\/(?!\/))/i.test(item.link)) return false
          names.add(item.name)
          return true
        })
      } catch {
        error.value = true
      } finally {
        loading.value = false
        pending = undefined
      }
    })()
    return pending
  }

  return { modules, loading, error, load }
}

export function useModuleCatalog() {
  const catalog = inject(moduleCatalogKey)
  const { theme } = useData()
  const url = computed(() => catalogUrl(theme.value))
  onMounted(() => catalog.load(url.value))
  return {
    modules: catalog.modules,
    loading: catalog.loading,
    error: catalog.error,
    load: () => catalog.load(url.value)
  }
}
'''

PORTAL_NAV_CSS = '''/* 顶部顺序：模块切换入口 → 主题按钮（子模块同样适用） */
@media (min-width: 768px) {
  .VPNavBar .content-body > .portal-nav { order: 0; }
  .VPNavBar .content-body > .search { order: 2; flex-grow: 0; margin-left: auto; }
  .VPNavBar .content-body > .appearance { order: 3; }
  .VPNavBar .content-body > .appearance::before { display: none; }
}
'''


# 门户子模块清单动态接口（PHP 实时扫描直接子目录的 site.json）
PORTAL_PHP = '''<?php
// 门户子模块清单：实时扫描直接子目录的 site.json，返回 JSON
// 由 md2website skill 生成，供门户首页 ModuleGrid 组件 fetch 使用
header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');
$base = rtrim(__DIR__, '/');
$scheme = (!empty($_SERVER['HTTPS']) && $_SERVER['HTTPS'] !== 'off') ? 'https' : 'http';
$host = isset($_SERVER['HTTP_HOST']) ? $_SERVER['HTTP_HOST'] : '';
$origin = $host ? ($scheme . '://' . $host) : '';
$prefix = rtrim(str_replace('\\\\', '/', dirname($_SERVER['SCRIPT_NAME'] ?? '/modules.json.php')), '/.');
$modules = [];
foreach (glob($base . '/*', GLOB_ONLYDIR) as $dir) {
    $name = basename($dir);
    $site = $dir . '/site.json';
    if (!is_file($site)) continue;
    $meta = json_decode((string)file_get_contents($site), true);
    if (!is_array($meta)) $meta = [];
    $modules[] = [
        'name' => $name,
        'title' => (isset($meta['title']) && $meta['title'] !== '') ? $meta['title'] : $name,
        'description' => isset($meta['description']) ? $meta['description'] : '',
        'link' => $origin . $prefix . '/' . rawurlencode($name) . '/',
        'color' => (isset($meta['color']) && is_string($meta['color']) && preg_match('/^#[0-9a-fA-F]{3,8}$/', $meta['color'])) ? $meta['color'] : null,
    ];
}
$order = ['shuxue'=>1,'yuwen'=>2,'wuli'=>3,'huaxue'=>4,'shengwu'=>5,'lishi'=>6,'zhengzhi'=>7,'dili'=>8,'shijuan'=>9,'yicuoti'=>10,'chuantongwenhua'=>11];
usort($modules, function ($a, $b) use ($order) {
    $oa = isset($order[$a['name']]) ? $order[$a['name']] : 999;
    $ob = isset($order[$b['name']]) ? $order[$b['name']] : 999;
    return $oa === $ob ? strcmp($a['name'], $b['name']) : ($oa - $ob);
});
echo json_encode($modules, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
'''

CUSTOM_CSS = '''/* ============ 科技感主题（深/浅双主题） ============ */

:root {
  --vp-c-brand-1: #6d5ef0;
  --vp-c-brand-2: #7c5cff;
  --vp-c-brand-3: #4f46e5;
  --vp-c-brand-soft: rgba(109, 94, 240, 0.14);
  --tech-cyan: #0891b2;
  --tech-gradient: linear-gradient(120deg, #0891b2 0%, #6d5ef0 55%, #a855f7 100%);
  --tech-glow-1: rgba(14, 165, 233, 0.09);
  --tech-glow-2: rgba(168, 85, 247, 0.07);
  --tech-grid: rgba(99, 102, 241, 0.05);
  /* 布局宽度：侧边栏 320；整站上限按视口分档，避免视口小于上限时左侧内容被侧边栏压住 */
  --vp-sidebar-width: 320px;
  --vp-layout-max-width: 1440px;
}

@media (min-width: 1560px) {
  :root { --vp-layout-max-width: 1560px; }
}

@media (min-width: 1660px) {
  :root { --vp-layout-max-width: 1640px; }
}

/* 正文阅读宽度（默认 688，默认主题里为 scoped 样式，需 !important 覆盖） */
.VPDoc.has-aside .content-container {
  max-width: 860px !important;
}

/* 右侧「本页目录」加宽（默认内容区 224 / 外层 256；宽屏才生效，避免挤压正文） */
@media (min-width: 1660px) {
  .VPDoc .aside {
    max-width: 312px;
  }
  .VPDoc .aside .aside-container,
  .VPDoc .aside .aside-curtain {
    width: 280px;
  }
}

.dark {
  --vp-c-brand-1: #22d3ee;
  --vp-c-brand-2: #38bdf8;
  --vp-c-brand-3: #7c5cff;
  --vp-c-brand-soft: rgba(34, 211, 238, 0.16);
  --tech-cyan: #22d3ee;
  --tech-gradient: linear-gradient(120deg, #22d3ee 0%, #6366f1 55%, #a855f7 100%);
  --tech-glow-1: rgba(34, 211, 238, 0.13);
  --tech-glow-2: rgba(168, 85, 247, 0.11);
  --tech-grid: rgba(148, 163, 184, 0.06);
}

/* 科技感背景：网格 + 光晕 */
body {
  background-color: var(--vp-c-bg);
  background-image:
    radial-gradient(ellipse 80% 60% at 18% -10%, var(--tech-glow-1), transparent 60%),
    radial-gradient(ellipse 70% 50% at 92% 110%, var(--tech-glow-2), transparent 60%),
    linear-gradient(var(--tech-grid) 1px, transparent 1px),
    linear-gradient(90deg, var(--tech-grid) 1px, transparent 1px);
  background-size: 100% 100%, 100% 100%, 44px 44px, 44px 44px;
  background-attachment: fixed;
}

/* 首页 Hero：渐变标题 + 发光按钮 */
.VPHero .name {
  background: var(--tech-gradient);
  -webkit-background-clip: text;
  background-clip: text;
  -webkit-text-fill-color: transparent;
}
.VPButton.brand {
  background-image: var(--tech-gradient);
  border: none;
  box-shadow: 0 6px 24px rgba(99, 102, 241, 0.4);
  transition: box-shadow 0.25s, transform 0.25s;
}
.VPButton.brand:hover {
  box-shadow: 0 10px 32px rgba(99, 102, 241, 0.6);
  transform: translateY(-2px);
}

/* 导航栏科技光边 */
.VPNavBar {
  border-bottom: 1px solid var(--vp-c-brand-soft);
  box-shadow: 0 1px 14px rgba(99, 102, 241, 0.10);
}

/* 文档标题：h1/h2 渐变文字，h2/h3 左侧装饰条，h4 品牌色 */
.vp-doc h1 {
  background: var(--tech-gradient);
  -webkit-background-clip: text;
  background-clip: text;
  -webkit-text-fill-color: transparent;
  padding-bottom: 14px;
  margin-bottom: 10px;
  border-bottom: 1px solid var(--vp-c-divider);
}
.vp-doc h2 {
  background: var(--tech-gradient);
  -webkit-background-clip: text;
  background-clip: text;
  -webkit-text-fill-color: transparent;
  position: relative;
  padding-left: 18px;
  margin-top: 42px;
}
.vp-doc h2::before {
  content: '';
  position: absolute;
  left: 0;
  top: 0.16em;
  bottom: 0.16em;
  width: 4px;
  border-radius: 2px;
  background: var(--tech-gradient);
}
.vp-doc h3 {
  position: relative;
  padding-left: 16px;
  color: var(--vp-c-brand-1);
}
.vp-doc h3::before {
  content: '';
  position: absolute;
  left: 0;
  top: 0.3em;
  bottom: 0.3em;
  width: 3px;
  border-radius: 2px;
  background: var(--tech-cyan);
}
.vp-doc h4 {
  color: var(--vp-c-brand-2);
}

/* 左侧目录（sidebar）美化：hover 背景 + 当前项渐变竖条 + 文字高亮 */
.VPSidebarItem.is-link .item {
  position: relative;
  border-radius: 6px;
  transition: background 0.15s ease;
}
.VPSidebarItem.is-link .item:hover {
  background: var(--vp-c-brand-soft);
}
.VPSidebarItem.is-link.is-active > .item {
  background: var(--vp-c-brand-soft);
}
.VPSidebarItem.is-link.is-active > .item::before {
  content: '';
  position: absolute;
  left: -14px;
  top: 6px;
  bottom: 6px;
  width: 3px;
  border-radius: 2px;
  background: var(--tech-gradient);
}
.VPSidebarItem.is-link.is-active > .item .text {
  color: var(--vp-c-brand-1);
  font-weight: 600;
}

/* 链接：渐变下划线 + 换行 */
.vp-doc a {
  color: var(--vp-c-brand-1);
  word-break: break-all;
  background-image: linear-gradient(currentColor, currentColor);
  background-position: 0 100%;
  background-size: 0 1px;
  background-repeat: no-repeat;
  transition: background-size 0.25s;
}
.vp-doc a:hover { background-size: 100% 1px; }

/* 代码块科技边框 */
.vp-doc div[class*='language-'] {
  border: 1px solid var(--vp-c-brand-soft);
  border-radius: 10px;
  box-shadow: 0 4px 24px rgba(99, 102, 241, 0.08);
  overflow-x: auto;
}

/* 表格表头 */
.vp-doc th { background: var(--vp-c-brand-soft); }

/* 引用块 */
.vp-doc blockquote {
  border-left: 3px solid var(--vp-c-brand-1);
  background: var(--vp-c-brand-soft);
  border-radius: 0 8px 8px 0;
}

/* Features 卡片 */
.VPFeature {
  border: 1px solid var(--vp-c-brand-soft);
  border-radius: 12px;
  transition: box-shadow 0.25s, transform 0.25s;
}
.VPFeature:hover {
  box-shadow: 0 8px 30px rgba(99, 102, 241, 0.18);
  transform: translateY(-3px);
}

/* 首页分类导航（大分组卡片） */
.group-nav {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 12px;
  margin: 20px 0 8px;
}
.group-card {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 16px 18px;
  border: 1px solid var(--vp-c-brand-soft);
  border-radius: 12px;
  background: var(--vp-c-bg-elv);
  color: var(--vp-c-text-1);
  text-decoration: none;
  background-image: none;
  transition: box-shadow 0.25s, transform 0.25s, border-color 0.25s;
}
.group-card:hover {
  border-color: var(--vp-c-brand-1);
  box-shadow: 0 8px 30px rgba(99, 102, 241, 0.18);
  transform: translateY(-3px);
  background-image: none;
}
.group-card-name {
  font-size: 18px;
  font-weight: 600;
  color: var(--vp-c-brand-1);
}
.group-card-count {
  font-size: 13px;
  color: var(--vp-c-text-2);
}
.group-card-chapters {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 6px;
}
.group-nav .chapter-link {
  font-size: 14px;
  color: var(--vp-c-brand-1);
  text-decoration: none;
  background-image: none;
  line-height: 1.5;
  word-break: break-all;
}
.group-nav .chapter-link:hover {
  color: var(--vp-c-brand-2);
  text-decoration: underline;
  text-underline-offset: 2px;
  background-image: none;
}

/* 滚动条 */
::-webkit-scrollbar { width: 8px; height: 8px; }
::-webkit-scrollbar-thumb {
  background: linear-gradient(var(--tech-cyan), var(--vp-c-brand-3));
  border-radius: 4px;
}

/* ============ 图片点击放大 ============ */
.vp-doc img {
  border-radius: 8px;
  cursor: zoom-in;
}
.vp-doc img.zoomable:hover {
  box-shadow: 0 4px 20px rgba(0, 0, 0, 0.18);
}
.img-zoom-mask {
  position: fixed;
  inset: 0;
  z-index: 9999;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 4vh 4vw;
  background: rgba(0, 0, 0, 0.82);
  cursor: zoom-out;
  opacity: 0;
  transition: opacity 0.18s ease;
}
.img-zoom-mask.open { opacity: 1; }
.img-zoom-mask img {
  max-width: 100%;
  max-height: 92vh;
  border-radius: 8px;
  box-shadow: 0 8px 40px rgba(0, 0, 0, 0.5);
  transform: scale(0.96);
  transition: transform 0.18s ease;
}
.img-zoom-mask.open img { transform: scale(1); }
/* ============ 目录收起开关 ============ */
.sidebar-toggle {
  display: none;
  align-items: center;
  gap: 6px;
  margin-right: 2px;
  padding: 5px 10px;
  border: 1px solid var(--vp-c-divider);
  border-radius: 6px;
  background: transparent;
  color: var(--vp-c-text-1);
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: color 0.15s, border-color 0.15s, background 0.15s;
}
.sidebar-toggle:hover {
  color: var(--vp-c-brand-1);
  border-color: var(--vp-c-brand-1);
  background: var(--vp-c-brand-soft);
}
.sidebar-toggle-icon {
  display: inline-flex;
  flex-shrink: 0;
}

/* 仅在桌面（侧边栏常驻）时显示收起按钮 */
@media (min-width: 960px) {
  .VPNavBar.has-sidebar .sidebar-toggle { display: inline-flex; }
}

/* 收起后：隐藏左侧目录，正文与顶部/局部导航占满整行 */
@media (min-width: 960px) {
  html.sidebar-collapsed .VPSidebar { display: none !important; }
  html.sidebar-collapsed .VPContent.has-sidebar { padding-left: 0 !important; padding-right: 0 !important; }
  html.sidebar-collapsed .VPLocalNav.has-sidebar { padding-left: 0 !important; }
  html.sidebar-collapsed .VPLocalNavOutlineDropdown .items { left: 32px !important; }
  html.sidebar-collapsed .VPNavBar.has-sidebar .wrapper { padding: 0 32px !important; }
  html.sidebar-collapsed .VPNavBar.has-sidebar .container { max-width: calc(var(--vp-layout-max-width) - 64px) !important; }
  html.sidebar-collapsed .VPNavBar.has-sidebar .content { padding-left: 0 !important; padding-right: 0 !important; }
  html.sidebar-collapsed .VPNavBar.has-sidebar .container > .title {
    position: static !important;
    width: auto !important;
    padding: 0 !important;
  }
  html.sidebar-collapsed .VPNavBarTitle.has-sidebar .title { border-bottom-color: transparent !important; }
}

/* ============ 移动端浮动目录导航 ============ */
.md2web-nav-fab {
  position: fixed;
  right: 16px;
  bottom: calc(18px + env(safe-area-inset-bottom, 0px));
  z-index: 50;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 11px 16px;
  border: none;
  border-radius: 999px;
  background-image: var(--tech-gradient);
  color: #fff;
  font-size: 14px;
  font-weight: 600;
  cursor: pointer;
  box-shadow: 0 8px 24px rgba(99, 102, 241, 0.45);
  transition: opacity 0.2s, transform 0.15s;
}
.md2web-nav-fab:active { transform: scale(0.95); }
.md2web-nav-fab.is-open { opacity: 0; pointer-events: none; }
.md2web-nav-fab-icon { display: inline-flex; flex-shrink: 0; }

.md2web-nav-backdrop {
  position: fixed;
  inset: 0;
  z-index: 60;
  background: rgba(15, 15, 30, 0.5);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.22s ease;
}
.md2web-nav-backdrop.is-open { opacity: 1; pointer-events: auto; }

.md2web-nav-sheet {
  position: fixed;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 70;
  display: flex;
  flex-direction: column;
  max-height: 82vh;
  background: var(--vp-c-bg);
  border-top: 1px solid var(--vp-c-divider);
  border-radius: 18px 18px 0 0;
  box-shadow: 0 -12px 40px rgba(0, 0, 0, 0.28);
  transform: translateY(100%);
  transition: transform 0.26s cubic-bezier(0.32, 0.72, 0, 1);
}
.md2web-nav-sheet.is-open { transform: translateY(0); }

.md2web-nav-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 16px 12px;
  border-bottom: 1px solid var(--vp-c-divider);
  flex: none;
}
.md2web-nav-title {
  font-size: 15px;
  font-weight: 700;
  background: var(--tech-gradient);
  -webkit-background-clip: text;
  background-clip: text;
  -webkit-text-fill-color: transparent;
}
.md2web-nav-close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border: 1px solid var(--vp-c-divider);
  border-radius: 8px;
  background: transparent;
  color: var(--vp-c-text-2);
  cursor: pointer;
}
.md2web-nav-close:hover { color: var(--vp-c-brand-1); border-color: var(--vp-c-brand-1); }

.md2web-nav-back {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 16px;
  border-bottom: 1px solid var(--vp-c-divider);
  flex: none;
}
.md2web-nav-backlink {
  display: inline-flex;
  align-items: center;
  padding: 6px 12px;
  border: 1px solid var(--vp-c-divider);
  border-radius: 999px;
  font-size: 13px;
  line-height: 1;
  color: var(--vp-c-brand-1);
  text-decoration: none;
  background: var(--vp-c-brand-soft);
}
.md2web-nav-backlink:hover { border-color: var(--vp-c-brand-1); }

.md2web-nav-body {
  overflow-y: auto;
  -webkit-overflow-scrolling: touch;
  padding: 8px 0 calc(16px + env(safe-area-inset-bottom, 0px));
  flex: 1 1 auto;
}

.md2web-nav-group {
  display: flex;
  align-items: center;
  gap: 6px;
  width: calc(100% - 16px);
  margin: 2px 8px;
  padding: 9px 12px;
  border: none;
  border-radius: 8px;
  background: transparent;
  font-size: 13px;
  font-weight: 700;
  line-height: 1.4;
  color: var(--vp-c-text-2);
  text-align: left;
  cursor: pointer;
  word-break: break-all;
}
.md2web-nav-group.md2web-nav-group-d0 {
  margin-top: 12px;
  font-size: 14px;
  color: var(--vp-c-brand-1);
}
.md2web-nav-group:hover { background: var(--vp-c-bg-soft); }
.md2web-nav-caret {
  flex: none;
  width: 12px;
  text-align: center;
  font-size: 11px;
  color: var(--vp-c-text-3);
}
.md2web-nav-group-text { flex: 1 1 auto; }

.md2web-nav-link {
  display: block;
  margin: 2px 8px;
  padding: 9px 12px;
  border-radius: 8px;
  font-size: 14px;
  line-height: 1.5;
  color: var(--vp-c-text-1);
  text-decoration: none;
  background-image: none;
  word-break: break-all;
  transition: background 0.15s, color 0.15s;
}
.md2web-nav-link:active { background: var(--vp-c-brand-soft); }
.md2web-nav-link.is-active {
  background: var(--vp-c-brand-soft);
  color: var(--vp-c-brand-1);
  font-weight: 600;
}

/* 桌面端侧边栏常驻，隐藏浮动导航 */
@media (min-width: 960px) {
  .md2web-nav { display: none; }
}

/* ============ 侧边栏顶部返回入口 ============ */
.sidebar-back {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 6px 0 10px;
  margin-bottom: 6px;
  border-bottom: 1px solid var(--vp-c-divider);
}
.sidebar-back-link {
  display: block;
  padding: 6px 10px;
  border-radius: 6px;
  font-size: 13px;
  font-weight: 500;
  color: var(--vp-c-brand-1);
  text-decoration: none;
  background: var(--vp-c-brand-soft);
}
.sidebar-back-link:hover { filter: brightness(0.97); }

'''

PORTAL_CSS = '''
/* ============ 校园风格：学院蓝 + 讲义纸 ============ */
:root {
  --campus-blue: #1f3a68;
  --campus-blue-soft: rgba(31, 58, 104, 0.08);
  --campus-red: #a63a2f;
  --campus-paper: #fbf8f1;
  --campus-card-bg: #fffdf8;
  --campus-line: rgba(31, 58, 104, 0.16);
  --campus-serif: 'Noto Serif SC', 'Songti SC', 'STSong', 'SimSun', Georgia, serif;
  --vp-c-brand-1: #1f3a68;
  --vp-c-brand-2: #2c4f86;
  --vp-c-brand-3: #16294a;
  --vp-c-brand-soft: rgba(31, 58, 104, 0.12);
  --vp-c-bg: #fbf8f1;
  --vp-c-bg-alt: #f4efe4;
  --vp-c-bg-soft: #f4efe4;
  --vp-c-bg-elv: #fffdf8;
  --vp-c-divider: rgba(31, 58, 104, 0.14);
  --vp-c-border: rgba(31, 58, 104, 0.18);
  --vp-c-gutter: rgba(31, 58, 104, 0.12);
  --vp-font-family-base: 'Noto Sans SC', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', system-ui, sans-serif;
  --vp-nav-bg-color: rgba(251, 248, 241, 0.92);
  --vp-sidebar-bg-color: #f7f2e7;
  --vp-code-block-bg: #f4efe4;
}
.dark {
  --campus-blue: #9db8e0;
  --campus-blue-soft: rgba(157, 184, 224, 0.12);
  --campus-red: #d98a7c;
  --campus-paper: #14181f;
  --campus-card-bg: #1a1f28;
  --campus-line: rgba(157, 184, 224, 0.2);
  --vp-c-brand-1: #9db8e0;
  --vp-c-brand-2: #b6cbe8;
  --vp-c-brand-3: #7d9bc9;
  --vp-c-brand-soft: rgba(157, 184, 224, 0.14);
  --vp-c-bg: #14181f;
  --vp-c-bg-alt: #10141a;
  --vp-c-bg-soft: #1a1f28;
  --vp-c-bg-elv: #1a1f28;
  --vp-c-divider: rgba(157, 184, 224, 0.16);
  --vp-c-border: rgba(157, 184, 224, 0.2);
  --vp-c-gutter: rgba(157, 184, 224, 0.14);
  --vp-nav-bg-color: rgba(20, 24, 31, 0.92);
  --vp-sidebar-bg-color: #10141a;
  --vp-code-block-bg: #10141a;
}

/* 讲义纸：横线稿纸 + 左侧装订线 */
body {
  background-color: var(--campus-paper);
  background-image:
    linear-gradient(90deg, transparent 0 63px, var(--campus-line) 63px 64px, transparent 64px),
    linear-gradient(var(--campus-line) 1px, transparent 1px);
  background-size: 100% 100%, 100% 32px;
  background-attachment: fixed;
}
@media (max-width: 767px) {
  body { background-image: linear-gradient(var(--campus-line) 1px, transparent 1px); }
}

/* 顶部导航：纸面 + 细线 */
.VPNavBar { box-shadow: none; border-bottom: 1px solid var(--vp-c-divider); }
.VPNavBar .VPNavBarTitle .title { font-family: var(--campus-serif); letter-spacing: 0.04em; }
.VPNavBar .VPNavBarMenuLink { font-size: 14px; }

/* 首页 Hero：衬线标题 + 校刊式副标题 */
.VPHome { position: relative; }
.VPHome .VPHero { padding-top: 88px; padding-bottom: 28px; }
.VPHome .VPHero .name,
.VPHome .VPHero .text {
  font-family: var(--campus-serif);
  font-size: 46px;
  line-height: 1.25;
  letter-spacing: 0.04em;
  background: none;
  -webkit-text-fill-color: currentColor;
  color: var(--campus-blue);
}
.VPHome .VPHero .tagline {
  font-size: 16px;
  letter-spacing: 0.06em;
  color: var(--vp-c-text-2);
  max-width: 640px;
}
.VPHome .VPHero .tagline::after {
  content: '';
  display: block;
  width: 56px;
  height: 3px;
  margin-top: 18px;
  background: var(--campus-red);
}
.VPHome .vp-doc { background: transparent; }
.VPHome .vp-doc h2 {
  font-family: var(--campus-serif);
  background: none;
  -webkit-text-fill-color: currentColor;
  color: var(--campus-blue);
}

/* 正文：衬线标题、讲义式引用与表格 */
.vp-doc h1, .vp-doc h2, .vp-doc h3 {
  font-family: var(--campus-serif);
  background: none;
  -webkit-text-fill-color: currentColor;
  color: var(--campus-blue);
  letter-spacing: 0.02em;
}
.vp-doc h2 { border-top: 1px solid var(--vp-c-divider); padding-top: 20px; }
.vp-doc blockquote {
  border-left: 3px solid var(--campus-red);
  background: var(--campus-blue-soft);
  border-radius: 0;
}
.vp-doc th { background: var(--campus-blue-soft); }
.vp-doc div[class*='language-'] {
  border: 1px solid var(--vp-c-divider);
  border-radius: 4px;
  box-shadow: none;
}
.VPFeature {
  border: 1px solid var(--vp-c-border);
  border-left: 3px solid var(--campus-blue);
  border-radius: 3px;
  background: var(--campus-card-bg);
}
.VPFeature:hover { box-shadow: 0 10px 24px rgba(31, 42, 68, 0.12); transform: translateY(-2px); }
.VPButton.brand {
  background-image: none;
  background-color: var(--campus-blue);
  border-radius: 3px;
  box-shadow: none;
}
.VPButton.brand:hover { background-color: var(--vp-c-brand-2); box-shadow: none; }
::-webkit-scrollbar-thumb { background: var(--campus-blue); border-radius: 4px; }

/* 顶部顺序：模块 → 全部模块 → 首页 → 主题切换（主题按钮排到导航之后） */
@media (min-width: 768px) {
  .VPNavBar .content-body > .portal-nav { order: 0; }
  .VPNavBar .content-body > .search { order: 2; flex-grow: 0; margin-left: auto; }
  .VPNavBar .content-body > .appearance { order: 3; }
  .VPNavBar .content-body > .appearance::before { display: none; }
}

@media (max-width: 767px) {
  .VPHome .VPHero { padding-top: 48px; }
  .VPHome .VPHero .name,
  .VPHome .VPHero .text { font-size: 30px; }
}
'''

HOME_TMPL = '''---
layout: home

hero:
  name: @@TITLE@@
  text: @@SUBTITLE@@
  tagline: @@TAGLINE@@
  actions:
    - theme: brand
      text: 开始阅读
      link: @@FIRST@@
    - theme: alt
      text: 文档首页
      link: @@FIRST@@

features:
@@FEATURES@@
---

@@GROUP_NAV@@

## 文档说明

本站在 Markdown 源文档基础上构建，支持左侧章节导航、页面内目录、全文搜索、代码复制、深浅色主题与图片放大。

- 源文档保持只读，本目录为构建副本
- 修改内容后执行 `./deploy.sh` 即可重新构建并部署
'''

# 门户站点：首页通过 ModuleGrid 组件动态加载子模块（fetch modules.json.php）
PORTAL_CONFIG_TMPL = '''import { defineConfig } from 'vitepress'
import { markDeadLinks } from './dead-links.mjs'

const base = `${(process.env.VP_BASE || '@@BASE@@').replace(/\\/+$/, '')}/`

export default defineConfig({
  lang: 'zh-CN',
  title: '@@TITLE@@',
  description: '@@DESC@@',
  head: [
    ['link', { rel: 'icon', href: `${base}favicon.svg` }]
  ],
  base,
  cleanUrls: true,
  ignoreDeadLinks: true,

  markdown: {
    lineNumbers: true,
    theme: { light: 'github-light', dark: 'github-dark' },
    config(md) {
      markDeadLinks(md, base)
      // mermaid 代码块：保留源码到 <pre class="mermaid">，由客户端 mermaid 渲染成 SVG
      const fence = md.renderer.rules.fence.bind(md.renderer.rules);
      md.renderer.rules.fence = (tokens, idx, options, env, self) => {
        const token = tokens[idx];
        if (token.info.trim() === 'mermaid') {
          return `<pre class="mermaid">${md.utils.escapeHtml(token.content)}</pre>`;
        }
        return fence(tokens, idx, options, env, self);
      };
      md.core.ruler.after('inline', 'escape_vue_syntax', (state) => {
        for (const token of state.tokens) {
          if (token.type !== 'inline' || !token.children) continue
          for (const child of token.children) {
            if (child.type === 'html_inline') {
              const raw = child.content
              if (/^<(?:https?:\\/\\/|mailto:|ftp:\\/\\/)/i.test(raw) && raw.length > 2) {
                const inner = raw.slice(1, -1)
                child.type = 'link'
                child.tag = 'a'
                child.attrs = [['href', inner]]
                child.markup = 'autolink'
                child.content = ''
                child.children = [{ type: 'text', content: inner, level: 0 }]
              } else if (/^<[A-Za-z][\\w.\\-]*(?::[\\w.\\-]+)?>/.test(raw)) {
                child.type = 'text'
                child.markup = ''
              }
            } else if (child.type === 'text' && child.content.includes('{')) {
              child.content = child.content
                .replace(/\\{\\{/g, '&#123;&#123;')
                .replace(/\\}\\}/g, '&#125;&#125;')
            }
          }
        }
      })
    }
  },

  themeConfig: {
    outline: { level: [2, 3], label: '本页章节' },
    nav: [],
    portal: {},
    sidebar: [],
    search: {
      provider: 'local',
      options: {
        translations: {
          button: { buttonText: '搜索', buttonAriaLabel: '搜索文档' },
          modal: {
            noResultsText: '没有找到结果',
            resetButtonTitle: '清除',
            footer: { selectText: '选择', navigateText: '切换', closeText: '关闭' }
          }
        }
      }
    },
    docFooter: { prev: '上一篇', next: '下一篇' },
    outlineTitle: '本页章节',
    returnToTopLabel: '回到顶部',
    sidebarMenuLabel: '目录',
    darkModeSwitchLabel: '主题',
    lastUpdated: false
  }
})
'''

# 门户首页：模块卡片由 ModuleGrid 组件动态加载（fetch modules.json.php）
PORTAL_HOME_TMPL = '''---
layout: home

hero:
  text: @@SUBTITLE@@
  tagline: @@TAGLINE@@
---

<ModuleGrid />
'''

PACKAGE_JSON = '''{
  "name": "@@NAME@@",
  "version": "1.0.0",
  "private": true,
  "scripts": {
    "dev": "vitepress dev docs --host 127.0.0.1 --port 5174",
    "build": "node docs/.vitepress/dead-links.mjs",
    "preview": "vitepress preview docs --host 127.0.0.1 --port 4173",
    "deploy": "./deploy.sh"
  },
  "devDependencies": {
    "parse5": "^7.2.1",
    "vitepress": "^1.6.4",
    "mermaid": "^11.4.0"
  }
}
'''

GITIGNORE = '''# 部署配置（含服务器敏感信息，勿提交）
.deploy-local.yml
.deploy-profile
deploy.conf

# COS 云存储配置（含密钥，勿提交）
.cos-local.yml

# 依赖
node_modules/

# 构建产物
docs/.vitepress/dist/
docs/.vitepress/cache/

# 更新前的配置备份
.backup/
'''

DEPLOY_README = '''# 部署配置说明

服务器信息只保存在本站点目录的 `.deploy-local.yml`（权限 600，已被 `.gitignore` 忽略），
不会提交到仓库，也不会随站点上传到服务器。

## 首次配置

生成站点时如果选择了配置服务器，`.deploy-local.yml` 已经存在；否则在站点目录执行：

    python3 ~/.workbuddy/skills/md2website/scripts/profile.py wizard --project "$(pwd)"

也可以直接执行 `./deploy.sh`，未找到配置时会自动进入同一个向导。

向导没有预置默认值：主机、登录账号、SSH 端口、远程目录、站点根路径都需要手动填写；
密码与 SSH 私钥至少填写一项。

## 查看当前配置

    python3 ~/.workbuddy/skills/md2website/scripts/profile.py show
    ./deploy.sh --dry-run

## 字段说明

| 字段 | 是否必填 | 说明 |
| --- | --- | --- |
| HOST | 必填 | 服务器域名或 IP，不要带协议、端口或路径 |
| USER | 必填 | 登录账号，建议使用只对远程目录有写权限的账号 |
| PORT | 必填 | SSH 端口，无默认值，例如 22 |
| REMOTE_DIR | 必填 | 远程部署目录，绝对路径，必须是站点专属目录 |
| SSH_KEY | 密码与私钥二选一 | 私钥路径，支持 `$HOME`；密码登录时留空 |
| PASSWORD | 密码与私钥二选一 | 登录密码；私钥登录时留空 |
| SITE_BASE | 必填 | 站点根路径，例如 `/` 或 `/docs/`，无默认值 |
| CLEAN_MODE | 可选 | 清理方式：manifest 只清上次部署的文件；all 清空目录（保留 .user.ini）；none 不清理 |
| BUILD_BEFORE_DEPLOY | 可选 | 部署前是否构建 |
| REMOTE_TMP | 可选 | 远程临时目录 |
| DIST_NAME | 可选 | 产物文件夹名（上传时） |
| UPLOAD_WITH_DIR | 可选 | 是否带文件夹一起上传 true / false |

## 多站点共用配置（可选）

默认每个站点独立配置。确实需要多个站点共用同一台服务器时，才显式创建并绑定配置档：

    python3 ~/.workbuddy/skills/md2website/scripts/profile.py set --name my-server \\
        HOST="doc.example.com" PORT="22" USER="deploy" \\
        REMOTE_DIR="/www/wwwroot/doc.example.com" SITE_BASE="/"
    python3 ~/.workbuddy/skills/md2website/scripts/profile.py bind --project "$(pwd)" --name my-server

## 安全边界

- 部署只写 `REMOTE_DIR` 与远程临时包，不执行 sudo、不重启服务、不修改 nginx 配置
- `REMOTE_DIR` 必须是站点专属目录，不能填 `/www/wwwroot`、`/var/www` 等多站点容器目录
- `manifest` 清单只记录本工具上传的文件，目录里其他程序的已有文件不会被删除
- 建议使用只对 `REMOTE_DIR` 有写权限的部署账号，而不是 root

## 部署后检查（nginx cleanUrls）

站点默认 `cleanUrls: true`，子页面 URL 不带 `.html`。宝塔 nginx 默认无 `try_files` 规则，
部署后请验证侧边栏子页面是否 404。若 404，在站点 nginx 配置的 server 块加：

    location / {
        try_files $uri $uri/ $uri.html /index.html;
    }

然后 `nginx -s reload`。
'''



def render(tmpl, values):
    """占位符 @@KEY@@ 替换，避免与 JS 的花括号冲突"""
    out = tmpl
    for k, v in values.items():
        out = out.replace(f'@@{k}@@', str(v))
    return out


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)
    if os.path.basename(path) == 'config.mjs':
        asset = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             'assets', 'dead-links.mjs')
        shutil.copy2(asset, os.path.join(os.path.dirname(path), 'dead-links.mjs'))


def copy_chapter(src_dir, dst_dir, src_root, url_map):
    """复制目录下所有 md 与图片/视频等媒体资源，保持相对结构；改写正文指向 .md 的链接为站点 URL。"""
    os.makedirs(dst_dir, exist_ok=True)
    count = {'md': 0, 'img': 0, 'vid': 0, 'link': 0}

    for dirpath, dirnames, filenames in os.walk(src_dir):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith('.')]
        relp = os.path.relpath(dirpath, src_dir)
        target_dir = dst_dir if relp == '.' else os.path.join(dst_dir, relp)
        os.makedirs(target_dir, exist_ok=True)
        main_md = pick_main_md(dirpath)
        main_src = os.path.join(dirpath, main_md) if main_md else None

        for fn in filenames:
            if fn in SKIP_FILES:
                continue
            src = os.path.join(dirpath, fn)
            ext = os.path.splitext(fn)[1].lower()
            if ext in ('.md', '.markdown'):
                # 主文档改名为 index.md，其余保留原名
                out_name = 'index.md' if (src == main_src) else fn
                try:
                    text = open(src, encoding='utf-8', errors='replace').read()
                except OSError:
                    text = None
                if text is not None:
                    text, n = rewrite_md_links(text, posix(os.path.relpath(dirpath, src_root)), url_map)
                    count['link'] += n
                    with open(os.path.join(target_dir, out_name), 'w', encoding='utf-8') as f:
                        f.write(text)
                else:
                    shutil.copy2(src, os.path.join(target_dir, out_name))
                count['md'] += 1
            elif ext in IMG_EXTS:
                shutil.copy2(src, os.path.join(target_dir, fn))
                count['img'] += 1
            elif ext in VIDEO_EXTS:
                shutil.copy2(src, os.path.join(target_dir, fn))
                count['vid'] += 1
    return count


def gen_portal(args):
    """生成门户站点骨架：顶部导航/首页由 modules.json 驱动，聚合子模块入口。"""
    out = os.path.abspath(args.out or os.path.join(os.getcwd(), 'outputs', 'md2website-portal'))
    if os.path.exists(out):
        if not args.force:
            print(f'输出目录已存在，拒绝覆盖: {out}\n'
                  f'如需重建请加 --force，或指定其他 --out', file=sys.stderr)
            return 1
        for item in GENERATED_ITEMS:
            p = os.path.join(out, item)
            if os.path.isdir(p):
                shutil.rmtree(p)
            elif os.path.exists(p):
                os.remove(p)
        print('已清理旧生成物（保留 .deploy-local.yml 与 node_modules）')

    title = args.title or '文档门户'
    site_name = args.name or to_ascii_slug(title, fallback='portal')
    base = args.base if args.base.endswith('/') else args.base + '/'

    docs = os.path.join(out, 'docs')
    vp = os.path.join(docs, '.vitepress')
    os.makedirs(vp, exist_ok=True)

    print(f'生成门户站点: {title}')
    print(f'输出:   {out}\n')

    # 动态子模块清单接口（PHP 实时扫描直接子目录）+ 首页动态卡片组件 + favicon
    write(os.path.join(docs, 'public', 'modules.json.php'), PORTAL_PHP)
    write(os.path.join(docs, 'public', 'favicon.svg'), make_favicon_svg(title))
    write(os.path.join(vp, 'config.mjs'), render(PORTAL_CONFIG_TMPL, {
        'TITLE': title,
        'DESC': args.subtitle or title,
        'BASE': base,
    }))
    write(os.path.join(vp, 'theme', 'index.mjs'), PORTAL_THEME_INDEX)
    write(os.path.join(vp, 'theme', 'ModuleGrid.vue'), PORTAL_MODULE_GRID)
    write(os.path.join(vp, 'theme', 'PortalNav.vue'), PORTAL_NAV)
    write(os.path.join(vp, 'theme', 'moduleCatalog.mjs'), PORTAL_MODULE_CATALOG)
    write(os.path.join(vp, 'theme', 'custom.css'), CUSTOM_CSS + PORTAL_CSS)

    write(os.path.join(docs, 'index.md'), render(PORTAL_HOME_TMPL, {
        'TITLE': title,
        'SUBTITLE': args.subtitle or '',
        'TAGLINE': '按模块整理，随时查阅。',
    }))
    write(os.path.join(out, 'package.json'), render(PACKAGE_JSON, {'NAME': site_name}))
    write(os.path.join(out, '.gitignore'), GITIGNORE)
    default_profile = re.sub(r'[^A-Za-z0-9._-]+', '-', os.path.basename(out).lower()).strip('-') or 'default'
    write(os.path.join(out, 'DEPLOY.md'), render(DEPLOY_README, {'NAME': default_profile}))

    skill_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    deploy_src = os.path.join(skill_dir, 'assets', 'deploy.sh')
    if os.path.isfile(deploy_src):
        shutil.copy2(deploy_src, os.path.join(out, 'deploy.sh'))
        os.chmod(os.path.join(out, 'deploy.sh'), 0o755)

    write_meta(out, '', title, site_name, base, role='portal')
    print(f'门户站点生成完成：{out}')
    print('下一步：')
    print(f'  cd {out}')
    print('  python3 <skill>/scripts/profile.py wizard --project .   # 配置服务器部署信息')
    print('  npm install && npm run dev                              # 本地预览')
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('source', nargs='?', default=None,
                    help='Markdown 源目录（--portal 模式可省略）')
    ap.add_argument('--out', default=None)
    ap.add_argument('--title', default=None)
    ap.add_argument('--subtitle', default=None)
    ap.add_argument('--name', default=None)
    ap.add_argument('--base', default='/')
    ap.add_argument('--portal', action='store_true',
                    help='生成门户站点（聚合子模块入口，无需源目录）')
    ap.add_argument('--force', action='store_true',
                    help='原地重建：清理旧生成物后重新生成，保留部署配置与依赖')
    ap.add_argument('--cos', action='store_true',
                    help='图片/视频等资源上传到腾讯云 COS 并改写引用（需已配置 COS）')
    ap.add_argument('--cos-config', default=None,
                    help='COS 配置文件路径（默认读站点 .cos-local.yml 或全局 ~/.md2website/cos.yml）')
    args = ap.parse_args()

    if args.portal:
        return gen_portal(args)

    if not args.source:
        ap.error('缺少 Markdown 源目录（或用 --portal 生成门户）')

    src = os.path.abspath(args.source)
    if not os.path.isdir(src):
        print(f'源目录不存在: {src}', file=sys.stderr)
        return 1

    out = os.path.abspath(args.out or os.path.join(os.getcwd(), 'outputs', 'md2website-site'))
    if os.path.exists(out):
        if not args.force:
            print(f'输出目录已存在，拒绝覆盖: {out}\n'
                  f'如需重建请加 --force，或指定其他 --out', file=sys.stderr)
            return 1
        for item in GENERATED_ITEMS:
            p = os.path.join(out, item)
            if os.path.isdir(p):
                shutil.rmtree(p)
            elif os.path.exists(p):
                os.remove(p)
        print('已清理旧生成物（保留 .deploy-local.yml 与 node_modules）')

    title = args.title or os.path.basename(src)
    site_name = args.name or to_ascii_slug(title)
    base = args.base if args.base.endswith('/') else args.base + '/'

    chapters, root_mds = find_md_dirs(src)
    if not chapters and not root_mds:
        print(f'在 {src} 下没有找到任何 Markdown 文件', file=sys.stderr)
        return 1

    docs = os.path.join(out, 'docs')
    os.makedirs(docs, exist_ok=True)

    print(f'源目录: {src}')
    print(f'输出:   {out}')
    print(f'发现 {len(chapters)} 个章节目录，{len(root_mds)} 个根级 Markdown\n')

    # ---- 预计算 slug 与「源相对路径 → URL」映射（供跨章节链接改写）----
    used_slugs = set()
    url_map = {}
    chapter_slugs = {}
    for name in chapters:
        src_dir = os.path.join(src, name)
        slug = slugify(name, used_slugs)
        chapter_slugs[name] = slug
        url_map.update(build_chapter_url_map(src_dir, slug, src))

    root_slugs = {}
    for fn in root_mds:
        stem = os.path.splitext(fn)[0]
        if stem.lower() in ('readme', 'index'):
            continue
        slug = slugify(stem, used_slugs)
        root_slugs[fn] = slug
        url_map[posix(fn)] = f"/{slug}"

    # ---- 逐章复制 ----
    chapter_entry = {}
    feature_items = []
    total = {'md': 0, 'img': 0, 'vid': 0, 'link': 0}
    groups = read_groups(src)
    if groups:
        print(f'  已读取分组配置 groups.json（{len(groups)} 组）')
    ordered = ordered_chapters(chapters, groups)

    for idx, name in enumerate(ordered, 1):
        src_dir = os.path.join(src, name)
        slug = chapter_slugs[name]
        cnt = copy_chapter(src_dir, os.path.join(docs, slug), src, url_map)
        total['md'] += cnt['md']
        total['img'] += cnt['img']
        total['vid'] += cnt['vid']
        total['link'] += cnt['link']
        num = f'{idx:02d}'

        tree = build_dir_tree(src_dir, slug)
        if len(tree) == 1 and 'items' not in tree[0]:
            # 单文档章节：章节名（专题名）作分组标题，文章标题作其子项，
            # 让导航里能看到专题名，而不只是文章标题
            heading = tree[0]['text']
            chapter_entry[name] = {"type": "group", "text": name,
                                   "items": [{"text": heading, "link": tree[0]['link']}]}
            feature_items.append(
                f'  - title: {json.dumps(num + " " + heading, ensure_ascii=False)}\n'
                f'    details: {json.dumps("共 " + str(cnt["md"]) + " 篇文档", ensure_ascii=False)}\n'
                f'    link: /{slug}/'
            )
            print(f'  ✓ {num} {heading}  → /{slug}/  '
                  f'(md {cnt["md"]}, img {cnt["img"]}, vid {cnt["vid"]})')
        else:
            # 多文档 或 含子目录：可折叠分组，标题用目录名
            chapter_entry[name] = {"type": "group", "text": name, "items": tree}
            feature_items.append(
                f'  - title: {json.dumps(num + " " + name, ensure_ascii=False)}\n'
                f'    details: {json.dumps("共 " + str(cnt["md"]) + " 篇文档", ensure_ascii=False)}\n'
                f'    link: /{slug}/'
            )
            print(f'  ✓ {num} {name}（{len(tree)} 项）→ /{slug}/')

    # ---- 组装侧边栏导航（支持 groups.json 按学段/主题分组）----
    if groups:
        nav_entries = []
        grouped_names = set()
        for g in groups:
            items = []
            for name in g['chapters']:
                if name not in chapter_entry:
                    print(f'  ! groups.json 引用了不存在的章节「{name}」，已忽略', file=sys.stderr)
                    continue
                items.append(to_sidebar_item(chapter_entry[name]))
                grouped_names.add(name)
            if items:
                nav_entries.append({"type": "group", "text": g['name'], "items": items})
        for name in ordered:
            if name not in grouped_names:
                nav_entries.append(chapter_entry[name])
    else:
        nav_entries = [chapter_entry[name] for name in ordered]

    # ---- 根级散装 Markdown 引用的图片目录（如 assets/）一并复制 ----
    # 章节目录内的资源已由 copy_chapter 复制，这里跳过章节子树，避免重复计数
    chapter_set = set(chapters)
    for dirpath, dirnames, filenames in os.walk(src):
        if os.path.relpath(dirpath, src) == '.':
            dirnames[:] = [d for d in dirnames
                           if d not in SKIP_DIRS and not d.startswith('.')
                           and d not in chapter_set]
        else:
            dirnames[:] = [d for d in dirnames
                           if d not in SKIP_DIRS and not d.startswith('.')]
        relp = os.path.relpath(dirpath, src)
        if relp == '.':
            continue
        target_dir = os.path.join(docs, relp)
        for fn in filenames:
            if fn in SKIP_FILES:
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext in IMG_EXTS:
                os.makedirs(target_dir, exist_ok=True)
                shutil.copy2(os.path.join(dirpath, fn), os.path.join(target_dir, fn))
                total['img'] += 1
            elif ext in VIDEO_EXTS:
                os.makedirs(target_dir, exist_ok=True)
                shutil.copy2(os.path.join(dirpath, fn), os.path.join(target_dir, fn))
                total['vid'] += 1

    # ---- 根级散装 Markdown ----
    for fn in root_mds:
        stem = os.path.splitext(fn)[0]
        if stem.lower() in ('readme', 'index'):
            continue
        slug = root_slugs[fn]
        target = os.path.join(docs, slug + '.md')
        try:
            text = open(os.path.join(src, fn), encoding='utf-8', errors='replace').read()
        except OSError:
            text = None
        if text is not None:
            text, n = rewrite_md_links(text, '.', url_map)
            total['link'] += n
            with open(target, 'w', encoding='utf-8') as f:
                f.write(text)
        else:
            shutil.copy2(os.path.join(src, fn), target)
        heading = stem
        nav_entries.append({"type": "single", "text": heading, "link": f"/{slug}"})
        total['md'] += 1
        print(f'  ✓ {heading}  → /{slug}')

    if not nav_entries:
        print('没有可用的文档条目', file=sys.stderr)
        return 1

    first = nav_entries[0]
    first_link = first_leaf_link(first) or '/'

    # ---- 生成配置 ----
    chapter_items = ',\n'.join(
        json.dumps(e, ensure_ascii=False) for e in nav_entries
    )
    # 单文件站点：左侧直接显示该文件的章节（h2 分组 + h3 链接），右侧 outline 关闭
    single_sidebar_items = None
    if len(nav_entries) == 1:
        single = nav_entries[0]
        single_link = first_leaf_link(single) or ''
        slug = single_link.strip('/')
        md_path = (os.path.join(docs, slug, 'index.md') if single_link.endswith('/')
                   else os.path.join(docs, slug + '.md'))
        items = build_single_sidebar(extract_headings(md_path, levels=(2, 3)), single_link)
        if items:
            single_sidebar_items = items

    if single_sidebar_items is not None:
        sidebar_items = json.dumps(single_sidebar_items, ensure_ascii=False)
        outline_val = 'false'
    else:
        sidebar_items = ("chapters.map((ch) => ch.type === 'group'"
                         " ? { text: ch.text, collapsed: true, items: ch.items }"
                         " : { text: ch.text, link: ch.link })")
        outline_val = "{ level: [2, 3], label: '本页章节' }"

    write(os.path.join(docs, '.vitepress', 'config.mjs'), render(CONFIG_TMPL, {
        'CHAPTER_ITEMS': chapter_items,
        'TITLE': title,
        'DESC': args.subtitle or title,
        'BASE': base,
        'FIRST': first_link,
        'OUTLINE': outline_val,
        'SIDEBAR_ITEMS': sidebar_items,
    }))
    write(os.path.join(docs, '.vitepress', 'theme', 'index.mjs'), THEME_INDEX)
    write(os.path.join(docs, '.vitepress', 'theme', 'SidebarToggle.vue'), SIDEBAR_TOGGLE)
    write(os.path.join(docs, '.vitepress', 'theme', 'SidebarBack.vue'), SIDEBAR_BACK)
    write(os.path.join(docs, '.vitepress', 'theme', 'FloatingNav.vue'), FLOATING_NAV)
    write(os.path.join(docs, '.vitepress', 'theme', 'PortalNav.vue'), PORTAL_NAV)
    write(os.path.join(docs, '.vitepress', 'theme', 'moduleCatalog.mjs'), PORTAL_MODULE_CATALOG)
    write(os.path.join(docs, '.vitepress', 'theme', 'custom.css'), CUSTOM_CSS + PORTAL_NAV_CSS)
    write(os.path.join(docs, 'public', 'favicon.svg'), make_favicon_svg(title))
    features = '\n'.join(feature_items) if feature_items else (
        f'  - title: 开始阅读\n    details: 打开第一篇文档\n    link: {first_link}')
    chapter_count = len(chapters) + len([fn for fn in root_mds
                                         if os.path.splitext(fn)[0].lower() not in ('readme', 'index')])
    tagline = f'共 {chapter_count} 个章节'
    if groups:
        parts = []
        for g in groups:
            cnt = sum(1 for n in g['chapters'] if n in chapter_entry)
            if cnt:
                parts.append(f'{g["name"]} {cnt}')
        if parts:
            tagline += ' · ' + ' · '.join(parts)
    # 首页「分类导航」：把 groups.json 的大分组（如 初中/高中/大学）渲染为可点击卡片
    group_nav = ''
    if groups:
        cards = []
        for g in groups:
            names = [n for n in g['chapters'] if n in chapter_entry]
            if not names:
                continue
            name_esc = (g['name'].replace('&', '&amp;').replace('<', '&lt;')
                        .replace('>', '&gt;').replace('"', '&quot;'))
            # 每个章节（专题）渲染为一个带专题名的链接，专题名直接列在分组下方
            chapter_links = []
            for n in names:
                link = first_leaf_link(chapter_entry[n])
                if not link:
                    continue
                rel = link.lstrip('/')
                n_esc = (n.replace('&', '&amp;').replace('<', '&lt;')
                         .replace('>', '&gt;').replace('"', '&quot;'))
                chapter_links.append(
                    '<a class="chapter-link" href="' + rel + '">' + n_esc + '</a>')
            if not chapter_links:
                continue
            cards.append(
                '<div class="group-card">'
                '<span class="group-card-name">' + name_esc + '</span>'
                '<span class="group-card-count">' + str(len(chapter_links)) + ' 个章节</span>'
                '<div class="group-card-chapters">' + ''.join(chapter_links) + '</div>'
                '</div>')
        if cards:
            group_nav = ('## 分类导航\n\n<div class="group-nav">\n  '
                         + '\n  '.join(cards) + '\n</div>')
    write(os.path.join(docs, 'index.md'), render(HOME_TMPL, {
        'TITLE': title,
        'SUBTITLE': args.subtitle or '文档站',
        'TAGLINE': tagline,
        'FIRST': first_link,
        'FEATURES': features if not groups else '',
        'GROUP_NAV': group_nav,
    }))
    write(os.path.join(out, 'package.json'), render(PACKAGE_JSON, {
        'NAME': site_name,
    }))
    write(os.path.join(out, '.gitignore'), GITIGNORE)
    default_profile = re.sub(r'[^A-Za-z0-9._-]+', '-',
                             os.path.basename(out).lower()).strip('-') or 'default'
    write(os.path.join(out, 'DEPLOY.md'), render(DEPLOY_README, {'NAME': default_profile}))

    # 复用本 skill 的部署脚本与说明
    skill_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    deploy_src = os.path.join(skill_dir, 'assets', 'deploy.sh')
    if os.path.isfile(deploy_src):
        shutil.copy2(deploy_src, os.path.join(out, 'deploy.sh'))
        os.chmod(os.path.join(out, 'deploy.sh'), 0o755)

    # 记录源目录与站点信息，供 sites.py / update.py 后续更新
    write_meta(out, src, title, site_name, base)

    # 自动执行一次语法修复，避免用户首次构建就失败
    fixed = 0
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import fix as fixer
        for dirpath, dirnames, filenames in os.walk(docs):
            dirnames[:] = [d for d in dirnames if d not in {'.vitepress', 'node_modules'}]
            for fn in filenames:
                if fn.lower().endswith(('.md', '.markdown')):
                    fixed += len(fixer.fix_file(os.path.join(dirpath, fn), dry=False))
    except Exception as e:
        print(f'  ! 自动修复跳过（{e}），可手动运行 fix.py')

    # ---- 可选：图片/视频等资源上传到腾讯云 COS 并改写引用（默认仍为本地存储）----
    if args.cos or args.cos_config:
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import cos as cosmod
            cfg_path, cfg_source = cosmod.find_config(args.cos_config, out)
            if args.cos_config and not os.path.isfile(cfg_path):
                print(f'\n⚠ 指定的 COS 配置文件不存在: {args.cos_config}，'
                      f'已跳过云存储，资源保持本地存储')
            elif not os.path.isfile(cfg_path):
                print(f'\n⚠ 未找到 COS 配置（{cfg_source}），已跳过云存储，资源保持本地存储')
                print('  可用 python3 cos.py set 写入全局配置，或 cos.py template 生成模板')
            else:
                cosdata = cosmod.parse_cfg(cfg_path)
                miss = cosmod.missing_of(cosdata)
                if miss:
                    print(f'\n⚠ COS 配置不完整（{cfg_source}），缺: {", ".join(miss)}，'
                          f'已跳过云存储，资源保持本地存储')
                    print('  补全后再执行: python3 cos.py sync "<站点目录>" 上传并改写')
                else:
                    try:
                        import qcloud_cos  # noqa: F401
                        sdk_ok = True
                    except ImportError:
                        sdk_ok = False
                    if not sdk_ok:
                        print('\n⚠ 未安装腾讯云 COS SDK，已跳过云存储，资源保持本地存储')
                        print('  安装后执行: pip install cos-python-sdk-v5')
                    else:
                        docs_root = os.path.join(out, 'docs')
                        n_assets = len(cosmod.iter_assets(docs_root))
                        print(f'\n上传资源到 COS（{cosdata["BUCKET"].strip()}，'
                              f'前缀 {cosmod.base_url(cosdata)}/）… 共 {n_assets} 个')
                        uploaded, failed, errors = cosmod.upload_docs(docs_root, cosdata, dry=False)
                        print(f'  上传成功 {uploaded}，失败 {failed}')
                        for rel, err in errors:
                            print(f'    ! {rel}: {err}')
                        if not failed:
                            rw_total, rw_files, _ = cosmod.rewrite_docs(
                                docs_root, cosmod.base_url(cosdata), dry=False)
                            print(f'  已改写 {rw_total} 处资源引用为云存储 URL（{rw_files} 个文件）')
                        else:
                            print('  部分资源上传失败，引用未改写，保持本地。')
        except Exception as e:
            print(f'\n⚠ COS 上传跳过（{e}），资源保持本地存储')

    summary = f'\n完成：{total["md"]} 篇 Markdown、{total["img"]} 张图片'
    if total.get('vid'):
        summary += f'、{total["vid"]} 个视频'
    if fixed:
        summary += f'，自动修复 {fixed} 处语法冲突'
    if total['link']:
        summary += f'，改写 md 链接 {total["link"]} 处'
    print(summary)

    # 环境检测：给出与当前机器匹配的后续指引
    try:
        import _env
        ok_node, node, ver, err = _env.check_node()
    except Exception:
        ok_node, ver, err = True, None, None

    if not ok_node:
        print('\n⚠ 未检测到可用的 Node.js 18+（构建必需）：')
        print(_env.node_install_hint())
        print(f'\n项目已生成：{out}')
        print('安装 Node.js 后再执行：cd 项目目录 && npm install && npm run dev')
        return 0

    print(f'\nNode {ver} 可用。下一步：')
    print(f'  cd {out}')
    print('  npm install        # 首次安装依赖，约 1-3 分钟')
    print('  npm run dev        # 本地预览 http://127.0.0.1:5174')
    print(f'\n部署前先看 DEPLOY.md 完成服务器配置。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
