# Figure style guide

Every SVG in the book follows these rules so figures look like one family and stay
readable on light and dark page backgrounds. (AGENTS.md section 6.4 is the source of
the rules; this file fixes the concrete values.)

## 1. File rules

- Hand-authored, self-contained SVG in the part's `figures/` folder; referenced from the
  chapter with a relative Markdown image link plus a one-sentence caption.
- File name: `chNN-short-slug.svg` (for example `ch04-slotted-page-layout.svg`).
- Root element: `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 W H" role="img"
  aria-labelledby="t d">` with **no** fixed `width`/`height`, so it scales.
- First children: `<title id="t">` (short name) and `<desc id="d">` (one or two sentences
  describing what the picture shows, enough to replace it for a screen reader).
- No external fonts, images, scripts, or `<foreignObject>`. No CSS outside an inline
  `<style>` block inside the SVG.
- Aim for 3 to 8 figures per chapter, 560 to 1000 units wide. Keep text at 12 units or larger.
- Check that the file parses as XML before committing (for example
  `python3 -c "import xml.dom.minidom,sys; xml.dom.minidom.parse(sys.argv[1])" FILE.svg`).

## 2. Light-panel approach (works on any page background)

1. The first drawn element is a full-size backing rectangle: `fill="#FAFAF7"`,
   `stroke="#D0D5DA"`, `rx="8"`. The figure therefore looks the same on white and dark pages.
2. All text sits on that backing or on a light concept fill (table below) and is colored
   `#1F2933` (primary) or `#52606D` (secondary captions inside the figure).
3. Strokes are mid-tone (the "stroke" column) so they remain visible on the backing.

## 3. Palette: one color per concept, for the whole book

| Concept | Fill (light) | Stroke (mid-tone) | Notes |
|---|---|---|---|
| Pages (on disk) | `#DCE9F5` | `#4A7FB5` | blue |
| Buffer-pool frames (unpinned) | `#D5EFEB` | `#2A9D8F` | teal |
| Pinned frames | `#FBE3D0` | `#D9822B` | orange; add a small pin-count badge |
| Dirty marker | `#B45309` (solid) | `#B45309` | small solid dot or "D" badge (white text) on a page or frame |
| Records / slots / rows | `#E1F0D6` | `#5B9A3C` | green |
| Keys / index nodes (B+tree, hash) | `#E7DFF3` | `#7B5EA7` | purple |
| WAL records | `#EBE0DA` | `#8D6E63` | warm brown |
| LSNs / log positions | `#F6DCE9` | `#C2185B` | magenta, monospace |
| Locks / waits / deadlock edges | `#F6D9D5` | `#C0392B` | red |
| Transactions / sessions / snapshots | `#E1E6EA` | `#5D6D7E` | slate |
| Replicas / network links | `#DDE1F5` | `#3F51B5` | indigo; primary has a thicker stroke |
| SQL text, tokens, syntax trees (front end) | `#EAF0C8` | `#7F8F1F` | olive; one color for the text and everything derived from it before planning |
| Plan operators | `#D7EEF8` | `#0277BD` | sky blue; saturated, so it stays distinct from pages |
| Neutral / unspecified layer | `#EEF2F6` | `#7A8794` | gray |
| **Highlight: current layer** | `#FFD54A` | `#B8860B` | reserved; used for nothing else |
| Free space / unused | `#FFFFFF` | `#9AA5B1` | dashed stroke (`stroke-dasharray="4 3"`) |

Colors must never be the only carrier of meaning: always add a text label or shape
difference (dashed = free, double border = pinned, and so on).

## 4. Typography and geometry

- Text: `font-family="system-ui, -apple-system, 'Segoe UI', sans-serif"`; bytes, hex, RIDs,
  LSNs and any code-like token use `font-family="ui-monospace, 'SF Mono', Menlo, Consolas, monospace"`.
- Sizes: titles 16, labels 13 (semi-bold 600 for box names), small annotations 12. Never below 12.
- Stroke widths: boxes 1.5, emphasized/primary 2.5, highlight 3, arrows 1.5.
  Box corners `rx="6"`. Arrowheads via a `<marker id="arrow">` with `fill="#52606D"`.
- Grid: 8-unit grid; 16-unit gutters between boxes; layer height 56.

## 5. Architecture diagram and layer variants

`book/part01-foundations/figures/ch01-architecture.svg` is the master diagram of
AGENTS.md section 2. Each layer is a `<g class="layer" id="layer-NAME">` with ids:

`layer-frontdoor`, `layer-sql`, `layer-planner`, `layer-executor`, `layer-txn`,
`layer-access`, `layer-buffer`, `layer-wal`, `layer-disk`, `layer-replication`.

Every chapter opens with the diagram with its layer highlighted. Generate the variant
rather than editing by hand:

    python3 tools/arch_variant.py frontdoor book/part01-foundations/figures/ch01-architecture-frontdoor.svg
    python3 tools/arch_variant.py buffer,access book/part02-storage-engine/figures/ch06-architecture.svg

The script copies the master and adds the class `hl` to the named layers (comma separated);
the master's inline `<style>` turns `hl` layers yellow (the reserved highlight color) and
everything else stays neutral. It also rewrites the `<title>` and appends a sentence to the `<desc>`
naming the highlighted layers. Use `--list` to print layer ids.

| Chapter(s) | Layer ids to highlight |
|---|---|
| 1 | `frontdoor` |
| 2, 3 | `disk` |
| 4, 5 | `access` (heap and slotted pages) |
| 6 | `buffer` |
| 7 | `access` |
| 8 to 11 | `access` |
| 12 to 14 | `sql` |
| 15 to 17 | `executor` |
| 18, 19 | `planner` |
| 20, 21 | `wal` |
| 22, 23 | `replication` |
| 24 to 26 | `txn` |
| 27 | `txn,executor` |
| 28 | all layers (use the master unchanged) |
