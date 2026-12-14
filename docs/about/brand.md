---
description: "The aiospanner isotype, its colors and the rules for using them in articles, diagrams and sites that link to the project, which is independent of Google."
---

# Brand

The isotype, the colors and the rules for using them. Use this page when you write about aiospanner, build a diagram for it or style a site that links to it.

aiospanner is an independent, unofficial project. It is not affiliated with, endorsed by or sponsored by Google. Cloud Spanner and Google Cloud are trademarks of Google LLC. The isotype is its own drawing: do not combine it with Google's logos or product icons, and do not redraw it to look like them.

## Isotype

A hexagonal nut with three arms at 120 degrees, inside a thin ring. Each arm ends in a node: three tasks that start from one place and run at the same time.

![The aiospanner isotype in petrol](../assets/brand/isotype.svg#only-light){ width="96" }
![The aiospanner isotype in light petrol](../assets/brand/isotype-dark.svg#only-dark){ width="96" }

| File | Use it on | Color |
|---|---|---|
| [`isotype.svg`](../assets/brand/isotype.svg) | Light backgrounds | Petrol 700 |
| [`isotype-dark.svg`](../assets/brand/isotype-dark.svg) | Dark backgrounds | Petrol 400 |
| [`isotype-white.svg`](../assets/brand/isotype-white.svg) | Petrol or other dark colored bars | White |
| [`favicon.svg`](../assets/brand/favicon.svg) | Browser tabs and app icons at 16 px | Petrol 700 in a light browser, petrol 400 in a dark one |

Rules:

- **One color.** Use the file that matches the background. The ring is part of the isotype; do not add other outlines, gradients or shadows.
- **Clear space.** Keep a margin of at least a quarter of the isotype's width on every side.
- **Smallest size.** Use `isotype*.svg` at 24 px or larger and `favicon.svg` below that. The hole in the nut and the ring close up at 16 px, so the favicon has neither.
- **Name.** Write the name in lowercase, `aiospanner`, with no space. Set it next to the isotype in the page's own text font. There is no logotype.

## Colors

The palette has two ramps, a petrol accent and a cool neutral. Both ramps keep one hue from the lightest step to the darkest.

| Step | Petrol | Neutral |
|---|---|---|
| 50 | `#EFF9FB` | `#F8FAFC` |
| 100 | `#D9F0F6` | `#F1F4F6` |
| 200 | `#B8E6F1` | `#E2E7E9` |
| 300 | `#77D8EF` | `#CFD5D8` |
| 400 | `#4EBBD4` | `#9AA3A8` |
| 500 | `#319EB6` | `#6A7378` |
| 600 | `#228195` | `#4B5459` |
| 700 | `#1D6878` | `#384146` |
| 800 | `#1C4F5B` | `#20282C` |
| 900 | `#18383F` | `#13191D` |
| 950 | `#102227` | `#090E11` |

The site stylesheet, `stylesheets/brand.css`, declares each step as `--asp-petrol-*` and `--asp-neutral-*`. Components use the theme's `--md-*` variables, which point at these steps, and never the steps themselves.

### Roles in each theme

| Role | Light theme | Dark theme |
|---|---|---|
| Page background | White | Neutral 900 |
| Code background | Material's light gray | Neutral 800 |
| Header and tabs | Page background | Page background |
| Isotype in the header | Petrol 700 | Petrol 400 |
| Link | Petrol 700 | Petrol 400 |
| Link on hover, focus | Petrol 800 | Petrol 300 |

### Contrast

WCAG 2 contrast ratios, measured on the two colors of each pair. Text needs 4.5:1. Icons, borders and the isotype need 3:1.

| Pair | Ratio | Use |
|---|---|---|
| Petrol 700 on white | 6.36:1 | Links and the isotype in the header, light theme |
| Petrol 700 on `#F5F5F5` | 5.83:1 | Links inside code and admonitions, light theme |
| Petrol 800 on white | 9.06:1 | Hover and focus, light theme |
| White on petrol 600 | 4.52:1 | The lightest fill that carries white text |
| Petrol 500 on white | 3.14:1 | Icons and borders only, never text |
| Petrol 300 on white | 1.63:1 | Fills only, never text, icons or borders |
| Petrol 400 on neutral 900 | 7.92:1 | Links and the isotype in the header, dark theme |
| Petrol 400 on neutral 800 | 6.70:1 | Links inside code, dark theme |
| Petrol 300 on neutral 900 | 10.85:1 | Hover and focus, dark theme |

Color never carries meaning alone. Admonitions, status messages and diagrams pair it with an icon or a label.
