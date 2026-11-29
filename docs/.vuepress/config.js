import { writeFileSync } from 'node:fs'
import { defineUserConfig } from 'vuepress'
import { viteBundler } from '@vuepress/bundler-vite'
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
  // VuePress rc.33 no longer auto-loads .vuepress/styles/index.scss;
  // it must be pointed at explicitly or the custom theme never applies.
  userStyle: '.vuepress/styles/index.scss',
  title: 'RootBot Framework',
  description:
    'A framework for building bots for Root on a normal user account: Bearer-token grpc-web auth, polled chat commands, LiveKit voice, and a full music bot as the reference example.',
  base: BASE,

  head: [
    ['link', { rel: 'icon', type: 'image/svg+xml', href: `${BASE}logo.svg` }],
    ['meta', { name: 'theme-color', content: '#f7f6f3' }],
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
        href: 'https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=JetBrains+Mono:wght@400;600&display=swap',
      },
    ],
  ],

  bundler: viteBundler({
    viteOptions: {
      ssr: {
        // theme-default rc.142's client helpers import bundler-only aliases
        // (@temp/*, vuepress/client); they must be bundled into the SSR
        // build instead of left external, or Node fails on '@internal/routes'.
        noExternal: ['@vuepress/theme-helper', '@vuepress/helper'],
      },
    },
  }),

  plugins: [seoPlugin],

  theme: defaultTheme({
    logo: '/logo.svg',
    // rc.142: the repo shortcut is gone; the GitHub link is a social link,
    // and the navbar option was renamed from `navbar` to `nav`.
    socialLinks: [
      {
        icon: 'github',
        link: 'https://github.com/driannsa/root-bot-framework',
        ariaLabel: 'GitHub repository',
      },
    ],

    nav: [
      { text: 'Home', link: '/' },
      { text: 'Guide', link: '/guide/' },
      { text: 'Reference', link: '/reference/architecture' },
    ],

    // theme-default rc.142 sidebar format: groups take `items`, and every
    // item must be an object, plain string paths crash its addBase().
    sidebar: {
      '/guide/': [
        {
          text: 'Guide',
          items: [
            { text: 'Getting Started', link: '/guide/' },
            { text: 'Write Your Own Bot', link: '/guide/write-your-own-bot' },
            { text: 'Plugins', link: '/guide/plugins' },
            { text: 'Token Capture', link: '/guide/token-capture' },
            { text: 'Lavalink', link: '/guide/lavalink' },
            { text: 'Configuration', link: '/guide/configuration' },
            { text: 'Deployment', link: '/guide/deployment' },
            { text: 'Troubleshooting', link: '/guide/troubleshooting' },
            { text: 'Limits', link: '/guide/limits' },
          ],
        },
      ],
      '/reference/': [
        {
          text: 'Reference',
          items: [
            { text: 'Architecture', link: '/reference/architecture' },
            { text: 'Library', link: '/reference/library' },
            { text: 'API Reference', link: '/reference/api' },
            { text: 'Music Bot', link: '/reference/musicbot' },
            { text: 'Standards', link: '/reference/standards' },
          ],
        },
      ],
    },

    editLink: false,
    lastUpdated: false,
    contributors: false,
  }),
})
