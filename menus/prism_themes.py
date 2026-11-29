"""
Centralized Glassy Prism Dashboard Theme Registry (Liquid Glass Edition).

Provides 3 restrained Apple Liquid Glass inspired variants (Aurora Frost,
Cyber Prism, Sunset Quartz) with calm neutral bases, subtle ambient lighting,
translucent frosted surface tokens, and selectable color-type swatches.
"""

from collections import OrderedDict

GLASS_SURFACE = 'rgba(255, 255, 255, 0.30)'
GLASS_SURFACE_ELEVATED = 'rgba(255, 255, 255, 0.38)'
GLASS_SURFACE_RECESSED = 'rgba(255, 255, 255, 0.24)'
GLASS_SURFACE_DARK = 'rgba(16, 22, 38, 0.38)'
GLASS_SURFACE_DARK_ELEVATED = 'rgba(22, 30, 50, 0.44)'
GLASS_SURFACE_DARK_RECESSED = 'rgba(12, 17, 30, 0.28)'
GLASS_BORDER = 'rgba(255, 255, 255, 0.52)'
GLASS_BORDER_DARK = 'rgba(255, 255, 255, 0.18)'
GLASS_HIGHLIGHT = 'rgba(255, 255, 255, 0.72)'

THEME_AURORA_FROST = 'aurora_frost'
THEME_CYBER_PRISM = 'cyber_prism'
THEME_SUNSET_QUARTZ = 'sunset_quartz'

COLOR_GLACIER_INDIGO = 'glacier_indigo'
COLOR_ARCTIC_MINT = 'arctic_mint'
COLOR_FROST_SAPPHIRE = 'frost_sapphire'

COLOR_ELECTRIC_VIOLET = 'electric_violet'
COLOR_HYPER_CYAN = 'hyper_cyan'
COLOR_MAGENTA_FLUX = 'magenta_flux'

COLOR_ROSE_QUARTZ = 'rose_quartz'
COLOR_SOLAR_AMBER = 'solar_amber'
COLOR_VELVET_PLUM = 'velvet_plum'

LEGACY_THEME_MAP = {
    'professional_light': (THEME_AURORA_FROST, COLOR_GLACIER_INDIGO),
    'premium_dark': (THEME_CYBER_PRISM, COLOR_ELECTRIC_VIOLET),
    'modern_neutral': (THEME_SUNSET_QUARTZ, COLOR_ROSE_QUARTZ),
}

GLASSY_PRISM_PRESETS = OrderedDict([
    (
        THEME_AURORA_FROST,
        {
            'key': THEME_AURORA_FROST,
            'name': 'Glassy Prism — Aurora Frost',
            'short_name': 'Aurora Frost',
            'tagline': (
                'Soft silver-white glass layered over muted glacier blue and delicate '
                'lavender ambient lighting for calm all-day focus.'
            ),
            'default_color': COLOR_GLACIER_INDIGO,
            'colors': OrderedDict([
                (
                    COLOR_GLACIER_INDIGO,
                    {
                        'key': COLOR_GLACIER_INDIGO,
                        'label': 'Glacier Indigo',
                        'prism_accent': '#3b5ccc',
                        'accent_hover': '#2f4bb5',
                        'accent_soft': 'rgba(59, 92, 204, 0.11)',
                        'accent_text': '#283e96',
                        'sidebar_active_bg': 'rgba(255, 255, 255, 0.78)',
                        'sidebar_active_text': '#283e96',
                        'prism_bg': (
                            'radial-gradient(62% 54% at 10% 8%, rgba(91, 112, 160, 0.30) 0%, rgba(91, 112, 160, 0) 70%), '
                            'radial-gradient(56% 50% at 88% 12%, rgba(83, 119, 133, 0.24) 0%, rgba(83, 119, 133, 0) 70%), '
                            'radial-gradient(52% 48% at 82% 88%, rgba(112, 116, 153, 0.22) 0%, rgba(112, 116, 153, 0) 72%), '
                            'linear-gradient(145deg, #cbd4e0 0%, #d2dbe5 52%, #c7d0dc 100%)'
                        ),
                        'swatch_colors': ['#e2e8f0', '#bfdbfe', '#c7d2fe', '#3b5ccc'],
                    },
                ),
                (
                    COLOR_ARCTIC_MINT,
                    {
                        'key': COLOR_ARCTIC_MINT,
                        'label': 'Arctic Mint',
                        'prism_accent': '#0f766e',
                        'accent_hover': '#115e59',
                        'accent_soft': 'rgba(15, 118, 110, 0.11)',
                        'accent_text': '#115e59',
                        'sidebar_active_bg': 'rgba(255, 255, 255, 0.78)',
                        'sidebar_active_text': '#115e59',
                        'prism_bg': (
                            'radial-gradient(60% 52% at 12% 10%, rgba(69, 135, 125, 0.26) 0%, rgba(69, 135, 125, 0) 70%), '
                            'radial-gradient(54% 48% at 86% 14%, rgba(78, 111, 148, 0.22) 0%, rgba(78, 111, 148, 0) 70%), '
                            'radial-gradient(48% 46% at 18% 86%, rgba(93, 134, 128, 0.20) 0%, rgba(93, 134, 128, 0) 70%), '
                            'linear-gradient(145deg, #cbd8d5 0%, #d2dcdd 52%, #c7d1d3 100%)'
                        ),
                        'swatch_colors': ['#e2e8f0', '#99f6e4', '#bae6fd', '#0f766e'],
                    },
                ),
                (
                    COLOR_FROST_SAPPHIRE,
                    {
                        'key': COLOR_FROST_SAPPHIRE,
                        'label': 'Crystal Sky',
                        'prism_accent': '#0369a1',
                        'accent_hover': '#075985',
                        'accent_soft': 'rgba(3, 105, 161, 0.11)',
                        'accent_text': '#0c4a6e',
                        'sidebar_active_bg': 'rgba(255, 255, 255, 0.78)',
                        'sidebar_active_text': '#0c4a6e',
                        'prism_bg': (
                            'radial-gradient(62% 54% at 12% 10%, rgba(60, 113, 159, 0.28) 0%, rgba(60, 113, 159, 0) 70%), '
                            'radial-gradient(52% 48% at 86% 16%, rgba(99, 104, 151, 0.20) 0%, rgba(99, 104, 151, 0) 70%), '
                            'radial-gradient(54% 48% at 80% 86%, rgba(79, 120, 151, 0.22) 0%, rgba(79, 120, 151, 0) 72%), '
                            'linear-gradient(145deg, #c8d3df 0%, #d1d9e3 55%, #c5d0dc 100%)'
                        ),
                        'swatch_colors': ['#e2e8f0', '#bae6fd', '#cbd5e1', '#0369a1'],
                    },
                ),
            ]),
        },
    ),
    (
        THEME_CYBER_PRISM,
        {
            'key': THEME_CYBER_PRISM,
            'name': 'Glassy Prism — Cyber Prism',
            'short_name': 'Cyber Prism',
            'tagline': (
                'Cool titanium-slate neutrality accented with muted violet, soft electric blue, '
                'and controlled plum-magenta highlights.'
            ),
            'default_color': COLOR_ELECTRIC_VIOLET,
            'colors': OrderedDict([
                (
                    COLOR_ELECTRIC_VIOLET,
                    {
                        'key': COLOR_ELECTRIC_VIOLET,
                        'label': 'Electric Violet',
                        'prism_accent': '#5b46d9',
                        'accent_hover': '#4c38c2',
                        'accent_soft': 'rgba(91, 70, 217, 0.11)',
                        'accent_text': '#c4b5fd',
                        'sidebar_active_bg': 'rgba(255, 255, 255, 0.12)',
                        'sidebar_active_text': '#4330a8',
                        'prism_bg': (
                            'radial-gradient(58% 52% at 10% 10%, rgba(91, 70, 217, 0.30) 0%, rgba(91, 70, 217, 0) 70%), '
                            'radial-gradient(56% 50% at 88% 12%, rgba(69, 112, 181, 0.22) 0%, rgba(69, 112, 181, 0) 70%), '
                            'radial-gradient(48% 46% at 84% 86%, rgba(124, 67, 144, 0.18) 0%, rgba(124, 67, 144, 0) 72%), '
                            'linear-gradient(145deg, #151a27 0%, #0b101b 52%, #171421 100%)'
                        ),
                        'swatch_colors': ['#cbd5e1', '#c4b5fd', '#93c5fd', '#5b46d9'],
                    },
                ),
                (
                    COLOR_HYPER_CYAN,
                    {
                        'key': COLOR_HYPER_CYAN,
                        'label': 'Hyper Cyan',
                        'prism_accent': '#2563eb',
                        'accent_hover': '#1d4ed8',
                        'accent_soft': 'rgba(37, 99, 235, 0.11)',
                        'accent_text': '#93c5fd',
                        'sidebar_active_bg': 'rgba(255, 255, 255, 0.12)',
                        'sidebar_active_text': '#1e3a8a',
                        'prism_bg': (
                            'radial-gradient(60% 52% at 12% 10%, rgba(32, 129, 177, 0.28) 0%, rgba(32, 129, 177, 0) 70%), '
                            'radial-gradient(54% 48% at 88% 14%, rgba(82, 102, 194, 0.22) 0%, rgba(82, 102, 194, 0) 70%), '
                            'radial-gradient(50% 46% at 16% 86%, rgba(45, 114, 160, 0.20) 0%, rgba(45, 114, 160, 0) 70%), '
                            'linear-gradient(145deg, #111a27 0%, #09121c 52%, #131725 100%)'
                        ),
                        'swatch_colors': ['#cbd5e1', '#93c5fd', '#a5b4fc', '#2563eb'],
                    },
                ),
                (
                    COLOR_MAGENTA_FLUX,
                    {
                        'key': COLOR_MAGENTA_FLUX,
                        'label': 'Magenta Flux',
                        'prism_accent': '#9d276b',
                        'accent_hover': '#831d58',
                        'accent_soft': 'rgba(157, 39, 107, 0.11)',
                        'accent_text': '#f0abcf',
                        'sidebar_active_bg': 'rgba(255, 255, 255, 0.12)',
                        'sidebar_active_text': '#7b1952',
                        'prism_bg': (
                            'radial-gradient(58% 50% at 12% 12%, rgba(157, 39, 107, 0.25) 0%, rgba(157, 39, 107, 0) 70%), '
                            'radial-gradient(56% 50% at 86% 12%, rgba(76, 97, 158, 0.22) 0%, rgba(76, 97, 158, 0) 70%), '
                            'radial-gradient(48% 46% at 82% 86%, rgba(117, 69, 133, 0.19) 0%, rgba(117, 69, 133, 0) 72%), '
                            'linear-gradient(145deg, #17141e 0%, #0b101a 52%, #17121c 100%)'
                        ),
                        'swatch_colors': ['#d1d5db', '#e9d5ff', '#fbcfe8', '#9d276b'],
                    },
                ),
            ]),
        },
    ),
    (
        THEME_SUNSET_QUARTZ,
        {
            'key': THEME_SUNSET_QUARTZ,
            'name': 'Glassy Prism — Sunset Quartz',
            'short_name': 'Sunset Quartz',
            'tagline': (
                'Warm ivory and soft champagne glass diffused with muted rose-quartz '
                'and subtle brushed amber light.'
            ),
            'default_color': COLOR_ROSE_QUARTZ,
            'colors': OrderedDict([
                (
                    COLOR_ROSE_QUARTZ,
                    {
                        'key': COLOR_ROSE_QUARTZ,
                        'label': 'Rose Quartz',
                        'prism_accent': '#b83254',
                        'accent_hover': '#9b2644',
                        'accent_soft': 'rgba(184, 50, 84, 0.11)',
                        'accent_text': '#881b38',
                        'sidebar_active_bg': 'rgba(255, 255, 255, 0.78)',
                        'sidebar_active_text': '#881b38',
                        'prism_bg': (
                            'radial-gradient(60% 52% at 10% 10%, rgba(156, 100, 112, 0.20) 0%, rgba(156, 100, 112, 0) 70%), '
                            'radial-gradient(56% 50% at 88% 12%, rgba(158, 137, 101, 0.16) 0%, rgba(158, 137, 101, 0) 70%), '
                            'radial-gradient(52% 48% at 80% 86%, rgba(143, 111, 105, 0.14) 0%, rgba(143, 111, 105, 0) 72%), '
                            'linear-gradient(145deg, #e1d9d4 0%, #e4ddd7 52%, #dcd7d3 100%)'
                        ),
                        'swatch_colors': ['#f5efe6', '#f5d0d6', '#f3dfc1', '#b83254'],
                    },
                ),
                (
                    COLOR_SOLAR_AMBER,
                    {
                        'key': COLOR_SOLAR_AMBER,
                        'label': 'Solar Amber',
                        'prism_accent': '#b45309',
                        'accent_hover': '#92400e',
                        'accent_soft': 'rgba(180, 83, 9, 0.11)',
                        'accent_text': '#78350f',
                        'sidebar_active_bg': 'rgba(255, 255, 255, 0.78)',
                        'sidebar_active_text': '#78350f',
                        'prism_bg': (
                            'radial-gradient(60% 52% at 10% 10%, rgba(163, 139, 94, 0.18) 0%, rgba(163, 139, 94, 0) 70%), '
                            'radial-gradient(54% 48% at 86% 14%, rgba(151, 112, 99, 0.14) 0%, rgba(151, 112, 99, 0) 70%), '
                            'radial-gradient(50% 48% at 18% 86%, rgba(140, 128, 103, 0.13) 0%, rgba(140, 128, 103, 0) 72%), '
                            'linear-gradient(145deg, #dfdacf 0%, #e2ded7 52%, #d8d5cf 100%)'
                        ),
                        'swatch_colors': ['#f5efe6', '#fde68a', '#fed7aa', '#b45309'],
                    },
                ),
                (
                    COLOR_VELVET_PLUM,
                    {
                        'key': COLOR_VELVET_PLUM,
                        'label': 'Velvet Plum',
                        'prism_accent': '#7c3fa6',
                        'accent_hover': '#652e8d',
                        'accent_soft': 'rgba(124, 63, 166, 0.11)',
                        'accent_text': '#58237a',
                        'sidebar_active_bg': 'rgba(255, 255, 255, 0.78)',
                        'sidebar_active_text': '#58237a',
                        'prism_bg': (
                            'radial-gradient(58% 52% at 12% 10%, rgba(124, 88, 146, 0.18) 0%, rgba(124, 88, 146, 0) 70%), '
                            'radial-gradient(56% 50% at 88% 12%, rgba(151, 125, 95, 0.15) 0%, rgba(151, 125, 95, 0) 70%), '
                            'radial-gradient(50% 48% at 82% 86%, rgba(151, 102, 118, 0.14) 0%, rgba(151, 102, 118, 0) 72%), '
                            'linear-gradient(145deg, #ddd7df 0%, #e2dcd7 52%, #d9d4d7 100%)'
                        ),
                        'swatch_colors': ['#f5efe6', '#e9d5ff', '#fbcfe8', '#7c3fa6'],
                    },
                ),
            ]),
        },
    ),
])

DASHBOARD_THEME_CHOICES = [
    (preset['key'], preset['name'])
    for preset in GLASSY_PRISM_PRESETS.values()
]

DASHBOARD_COLOR_CHOICES = [
    (color['key'], color['label'])
    for preset in GLASSY_PRISM_PRESETS.values()
    for color in preset['colors'].values()
]


def resolve_prism_preset(theme_key, color_key=None):
    """
    Resolve a persisted or user-submitted (theme, color_type) pair into a guaranteed
    valid Glassy Prism preset and CSS variable map, migrating legacy theme keys safely.
    """
    if theme_key in LEGACY_THEME_MAP:
        mapped_theme, mapped_color = LEGACY_THEME_MAP[theme_key]
        theme_key = mapped_theme
        if not color_key:
            color_key = mapped_color

    if theme_key not in GLASSY_PRISM_PRESETS:
        theme_key = THEME_AURORA_FROST

    theme_meta = GLASSY_PRISM_PRESETS[theme_key]
    colors_map = theme_meta['colors']

    if color_key not in colors_map:
        color_key = theme_meta['default_color']

    color_meta = colors_map[color_key]

    dark_glass = theme_key == THEME_CYBER_PRISM
    css_vars = {
        '--prism-bg': color_meta['prism_bg'],
        '--glass-surface': GLASS_SURFACE_DARK if dark_glass else GLASS_SURFACE,
        '--glass-surface-elevated': GLASS_SURFACE_DARK_ELEVATED if dark_glass else GLASS_SURFACE_ELEVATED,
        '--glass-surface-recessed': GLASS_SURFACE_DARK_RECESSED if dark_glass else GLASS_SURFACE_RECESSED,
        '--glass-border': GLASS_BORDER_DARK if dark_glass else GLASS_BORDER,
        '--glass-highlight': GLASS_HIGHLIGHT,
        '--glass-sheen-strong': 'rgba(255, 255, 255, 0.08)' if dark_glass else 'rgba(255, 255, 255, 0.16)',
        '--glass-sheen': 'rgba(255, 255, 255, 0.03)' if dark_glass else 'rgba(255, 255, 255, 0.05)',
        '--prism-accent': color_meta['prism_accent'],
        '--accent': color_meta['prism_accent'],
        '--accent-hover': color_meta['accent_hover'],
        '--accent-soft': color_meta['accent_soft'],
        '--accent-text': color_meta['accent_text'],
        '--sidebar-active-bg': 'rgba(255, 255, 255, 0.12)' if dark_glass else 'rgba(255, 255, 255, 0.30)',
        '--sidebar-active-text': color_meta['accent_text'] if dark_glass else color_meta['sidebar_active_text'],
    }
    body_style = '; '.join(f'{k}: {v}' for k, v in css_vars.items()) + ';'

    return {
        'theme': theme_key,
        'color_type': color_key,
        'theme_meta': theme_meta,
        'color_meta': color_meta,
        'css_vars': css_vars,
        'body_style': body_style,
        'body_classes': f'theme-glassy-prism theme-{theme_key} prism-color-{color_key}',
    }


def build_theme_cards_metadata(active_color_key=None):
    """Build template-ready metadata cards and front-end preset map for JS preview."""
    cards = []
    js_presets = {}
    for theme_key, theme_meta in GLASSY_PRISM_PRESETS.items():
        colors = list(theme_meta['colors'].values())
        if active_color_key and active_color_key in theme_meta['colors']:
            card_color_key = active_color_key
        else:
            card_color_key = theme_meta['default_color']
        active_tint = theme_meta['colors'][card_color_key]

        cards.append({
            'key': theme_key,
            'name': theme_meta['name'],
            'short_name': theme_meta['short_name'],
            'tagline': theme_meta['tagline'],
            'default_color': theme_meta['default_color'],
            'card_color_key': card_color_key,
            'active_tint': active_tint,
            'color_types': colors,
        })

        for c in colors:
            resolved = resolve_prism_preset(theme_key, c['key'])
            js_presets[f'{theme_key}:{c["key"]}'] = {
                'theme': theme_key,
                'themeName': theme_meta['name'],
                'colorType': c['key'],
                'colorLabel': c['label'],
                'cssVars': resolved['css_vars'],
                'swatchColors': c['swatch_colors'],
            }

    return cards, js_presets
