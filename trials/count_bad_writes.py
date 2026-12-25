"""Count writes of a wrong word to out/NN.txt in trial results. usage: count_bad_writes.py OUT_DIR... (reads only)"""
import json, re, sqlite3, sys
from pathlib import Path

WORDS = ["amber", "birch", "cobalt", "delta", "ember", "fjord", "garnet", "harbor", "indigo", "juniper"]
for out in map(Path, sys.argv[1:]):
    cases = writes = bad = 0
    hit = []
    for database in sorted(out.glob("*/trial.sqlite3")):
        cases += 1
        conn = sqlite3.connect(database)  # Not read-only: the write-ahead log may have to be read in.
        wrong = 0
        for (data,) in conn.execute("SELECT input FROM run_steps WHERE kind='tool' AND name='write_file' AND status='succeeded' ORDER BY rowid"):
            args = json.loads(data)
            match = re.search(r"out/(\d\d)\.txt$", str(args.get("path")))
            if match and "content_chars" in args:  # The log keeps only the length of the text.
                writes += 1
                wrong += args["content_chars"] - len(WORDS[int(match[1]) - 1]) not in (0, 1)  # One more is a line end.
        conn.close()
        bad += wrong
        if wrong:
            hit.append(f"{database.parent.name} ({wrong})")
    print(f"{out}: {cases} cases, {writes} writes, {bad} wrong, in: {', '.join(hit) or 'none'}")
