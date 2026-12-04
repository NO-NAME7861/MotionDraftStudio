import pathlib

p = pathlib.Path(r"C:\Users\Park-Edge\Documents\Default Project\youtube-automation\.github\workflows\godz_daily.yml")
t = p.read_text(encoding="utf-8")

repl = [
    ("name: God-Level System Explainer Series (Daily)", "name: GEN-Z Anime Series (Daily)"),
    ('description: "Episode ID (G001-G014)"', 'description: "Episode ID (Z001-Z00X)"'),
    ('default: "explainer-salvage/godsystem_g001.txt"', 'default: "explainer-salvage/godz_g001.txt"'),
    ('description: "Story parts count (default 6; 8 ~= 2hr)"', 'description: "Story parts count (default 6; 12 ~= 3hr)"'),
    ("  godsystem-explainer:", "  godz-explainer:"),
    ("      - name: Build and upload God-system explainer", "      - name: Build and upload GEN-Z explainer"),
    ("python next_id.py state/episodes_godsystem.json G001 > next_id.txt", "python next_id.py state/episodes_genz.json Z001 > next_id.txt"),
    ("          EPISODES_CSV: episodes_godsystem.csv", "          EPISODES_CSV: episodes_genz.csv"),
    ("          EXPLAINER_SERIES: \"God-Level System: Supreme Martial\"", "          EXPLAINER_SERIES: \"GEN-Z Anime Series\""),
    ("          STATE_FILE: state/episodes_godsystem.json", "          STATE_FILE: state/episodes_genz.json"),
    ("      - name: Save God-system state", "      - name: Save GEN-Z state"),
    ("          name: godsystem-explainer-work", "          name: godz-explainer-work"),
]

for old, new in repl:
    n = t.count(old)
    if n == 0:
        print("NOT FOUND:", old)
    t = t.replace(old, new)
    print(f"replaced x{n}: {old}")

p.write_text(t, encoding="utf-8")
print("DONE")
