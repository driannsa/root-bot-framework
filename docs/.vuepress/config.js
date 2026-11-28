import { writeFileSync } from 'node:fs'
import { defineUserConfig } from 'vuepress'
import { webpackBundler } from '@vuepress/bundler-webpack'
import { defaultTheme } from '@vuepress/theme-default'

const SITE_URL = 'https://driannsa.github.io'
const BASE = '/root-bot-framework/'
const OG_IMAGE = `${SITE_URL}${BASE}og.png`

const pageUrl = (path) => {
  const clean = path.endsWith('/') ? path : path.replace(/\.html$/, '')
  return `${SITE_URL}${BASE}${clean.replace(/^\//, '')}`
}

// Adds per-page canonical + Open Graph + Twitter tags from each page's
// frontmatter title/description, and writes sitemap.xml at build time.
const seoPlugin = {
  name: 'rootbot-seo',
  extendsPage(page) {
    const title = page.frontmatter.title || page.title
    const description = page.frontmatter.description
    if (!description) return
    const url = pageUrl(page.path)
    page.frontmatter.head = [
      ...(page.frontmatter.head || []),
      ['link', { rel: 'canonical', href: url }],
      ['meta', { property: 'og:title', content: title }],
      ['meta', { property: 'og:description', content: description }],
      ['meta', { property: 'og:type', content: 'article' }],
      ['meta', { property: 'og:url', content: url }],
      ['meta', { property: 'og:image', content: OG_IMAGE }],
      ['meta', { name: 'twitter:title', content: title }],
      ['meta', { name: 'twitter:description', content: description }],
      ['meta', { name: 'twitter:image', content: OG_IMAGE }],
    ]
  },
  onGenerated(app) {
    const urls = app.pages
      .filter((page) => page.path !== '/404.html')
      .map((page) => pageUrl(page.path))
      .sort()
    const today = new Date().toISOString().slice(0, 10)
    const body = urls
      .map(
        (url) =>
          `  <url>\n    <loc>${url}</loc>\n    <lastmod>${today}</lastmod>\n  </url>`,
      )
      .join('\n')
    writeFileSync(
      app.dir.dest('sitemap.xml'),
      `<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n${body}\n</urlset>\n`,
    )
  },
}

export default defineUserConfig({
  lang: 'en-US',
  title: 'RootBot Framework',
  description:
    'A framework for building bots for Root: run a normal user account headlessly as a bot — Bearer-token grpc-web auth, polled chat commands, LiveKit voice — with a full music bot included as the reference example.',
  base: BASE,

  head: [
    ['link', { rel: 'icon', type: 'image/svg+xml', href: `${BASE}logo.svg` }],
    ['meta', { name: 'theme-color', content: '#0f1114' }],
    [
      'meta',
      {
        name: 'keywords',
        content:
          'Root app bot, Root music bot, headless bot for Root, rootapp bot framework, LiveKit bot, Discord alternative bot',
      },
    ],
    ['meta', { property: 'og:site_name', content: 'RootBot Framework' }],
    ['meta', { property: 'og:type', content: 'website' }],
    ['meta', { property: 'og:image', content: OG_IMAGE }],
    ['meta', { name: 'twitter:card', content: 'summary_large_image' }],
    ['link', { rel: 'preconnect', href: 'https://fonts.googleapis.com' }],
    [
      'link',
      { rel: 'preconnect', href: 'https://fonts.gstatic.com', crossorigin: '' },
    ],
    [
      'link',
      {
        rel: 'stylesheet',
        href: 'https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600&family=JetBrains+Mono:wght@400;600&display=swap',
      },
    ],
  ],

  bundler: webpackBundler(),

  plugins: [seoPlugin],

  theme: defaultTheme({
    logo: '/logo.svg',
    repo: 'driannsa/root-bot-framework',

    navbar: [
      { text: 'Home', link: '/' },
      { text: 'Guide', link: '/guide/' },
      { text: 'Reference', link: '/reference/architecture' },
    ],

    sidebar: {
      '/guide/': [
        {
          text: 'Guide',
          children: [
            '/guide/',
            '/guide/token-capture',
            '/guide/lavalink',
            '/guide/configuration',
            '/guide/deployment',
            '/guide/troubleshooting',
            '/guide/limits',
          ],
        },
      ],
      '/reference/': [
        {
          text: 'Reference',
          children: [
            '/reference/architecture',
            '/reference/library',
            '/reference/musicbot',
          ],
        },
      ],
    },

    editLink: false,
    lastUpdated: false,
    contributors: false,
  }),
})
