SPIDEY CRICKET SCORECARD FONTS

Upload main.py and the complete fonts/ folder together in the same project directory.
The scorecard renderer loads fonts from ./fonts relative to main.py.

Configured style roles:
- Player/team names: Inter ExtraBold
- Score/statistics: Roboto Condensed Bold (uses bundled Noto Sans Condensed Bold fallback if the exact file is not present)
- Headings: Oswald Bold (uses bundled Inter ExtraBold fallback if the exact file is not present)
- Unicode/script fallback: bundled Noto Sans family files

Do not upload main.py without the fonts/ folder if you want consistent scorecard typography across hosts.
