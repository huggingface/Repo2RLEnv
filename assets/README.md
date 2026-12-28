# Repo2RLEnv artwork

![Repo2RLEnv — Build RL environments for coding agents](banner.png)

Open [index.html](index.html) in a browser from a checkout to preview the artwork
and toggle each layer. The gallery works offline. To share the whole folder, run
this command from the repository root and unzip the resulting archive.

```bash
git archive --format=zip --output=Repo2RLEnv-artwork.zip HEAD assets/
```

## Choose a file

| Use | Files |
| --- | --- |
| README banner | [Web PNG](banner.png) · [Full color PNG](banner-full-color.png) · [Editable HTML](banner.html) |
| Video title | [Layered PSD](video/Repo2RLEnv.psd) · [Full frame PNG](video/banner-full-bleed.png) · [Individual layers](video/layers/) |
| Original illustration | [Source PNG](video/layers/01-island.png) · [WebP](island.webp) |
| Transparent wordmark | [SVG](marks/wordmark.svg) · [PNG](marks/wordmark.png) |
| Wordmark with tagline | [SVG](marks/title.svg) · [PNG](marks/title.png) |
| Tagline | [SVG](marks/tagline.svg) · [PNG](marks/tagline.png) |
| Cursor | [SVG](marks/cursor.svg) · [PNG](marks/cursor.png) |
| Diagrams | [Workspace](readme/workspace.svg) · [Grading](readme/grading.svg) · [Tasksmith](readme/tasksmith.svg) · [PNG exports](readme/) |
| Colors | [GIMP palette](palette.gpl) |

## Use the layers in a video

Import the PSD as a composition, or stack the five [PNG files](video/layers/)
at the same scale and center on a **2172 × 724** canvas. Place `01` at the
bottom and `05` on top. The island, sky, computer and robot share the first
layer. The stars, wordmark, tagline and cursor move independently.

For a 16:9 or vertical frame, use the tightly cropped [transparent marks](marks/)
to position the title independently of the illustration. The wordmark is drawn
with vector paths. The tagline uses Menlo, with Consolas and monospace fallbacks.
The PNGs preserve the lettering on machines without those fonts.

## Edit the banner

Keep [island.webp](island.webp) beside [banner.html](banner.html). Edit the
SVG lettering or caption in the HTML, then capture the banner at its native
size on a transparent background. Save the full-color render as
`banner-full-color.png` and an indexed copy as `banner.png` for the main README.

The original illustration was generated with OpenAI’s built-in image generator
using [this prompt](artwork-prompt.txt). The [alternate layouts](archive/variations/),
[earlier banners](archive/earlier/) and [desktop and mobile previews](archive/preview/)
are kept for reference.
