"""Render the Open Graph card (1200x630) into docs/.vuepress/public/og.png.

Run in CI before the VuePress build (the PNG is a build artifact and is
not committed). Needs Pillow and a DejaVu Sans Mono font, both standard
on Ubuntu runners:  pip install pillow && python3 scripts/make-og.py
"""
from PIL import Image, ImageDraw, ImageFont

W, H = 1200, 630
BG = (247, 246, 243)
PANEL = (255, 255, 255)
INK = (55, 53, 47)
MUTED = (115, 114, 109)
AMBER = (46, 170, 220)

FB = '/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf'
FR = '/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf'


def main():
    img = Image.new('RGB', (W, H), BG)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 10], fill=AMBER)
    d.rounded_rectangle([72, 88, 168, 184], radius=18, fill=PANEL,
                        outline=AMBER, width=3)
    for i, h in enumerate([28, 52, 72, 44]):
        x = 94 + i * 20
        d.rounded_rectangle([x, 120 - h // 2, x + 10, 120 + h // 2],
                            radius=5, fill=AMBER)
    d.text((72, 232), 'RootBot Framework',
           font=ImageFont.truetype(FB, 64), fill=INK)
    d.text((72, 318), 'Run a Root user account headlessly as a bot.',
           font=ImageFont.truetype(FR, 30), fill=MUTED)
    d.text((72, 362), 'Chat commands - LiveKit voice - a full music bot.',
           font=ImageFont.truetype(FR, 30), fill=MUTED)
    d.text((72, 452), 'NO PAID BOT SLOT REQUIRED',
           font=ImageFont.truetype(FB, 26), fill=AMBER)
    box = [
        '+- MUSIC DASHBOARD --------------+',
        '| Status: PLAYING                |',
        '| Never Gonna Give You Up        |',
        '| > 1:24 ======-------- 3:35     |',
        '+--------------------------------+',
        '| Vol 100  Loop: off             |',
        '| Autoplay: on                   |',
        '+--------------------------------+',
    ]
    f = ImageFont.truetype(FR, 19)
    x0, y0 = 700, 120
    d.rounded_rectangle([x0 - 18, y0 - 18, x0 + 452, y0 + len(box) * 26 + 14],
                        radius=12, fill=PANEL)
    for i, line in enumerate(box):
        d.text((x0, y0 + i * 26), line, font=f,
               fill=AMBER if '====' in line else INK)
    d.text((72, 556), 'driannsa.github.io/root-bot-framework',
           font=ImageFont.truetype(FR, 22), fill=MUTED)
    img.save('docs/.vuepress/public/og.png')
    print('og.png written')


if __name__ == '__main__':
    main()
