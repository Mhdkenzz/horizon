import sys
from pathlib import Path
w = Path(sys.argv[1]); w.mkdir(parents=True, exist_ok=True)
(w/"shopping.txt").write_text("milk\neggs\nbread\nMilk\napples\nwashing up liquid\neggs\nbananas\ncheese\ntoilet paper\n")
(w/"expenses.csv").write_text("date,category,amount\n2026-12-01,rent,1200.00\n2026-12-02,groceries,84.35\n2026-12-05,transport,42.10\n2026-12-09,groceries,61.20\n2026-12-12,eating out,57.90\n2026-12-15,transport,18.00\n2026-12-19,eating out,33.45\n2026-12-20,gifts,120.00\n")
(w/"trip.txt").write_text("Japan, 3 to 14 April. Tokyo 5 nights, Kyoto 4, Osaka 2. Cold evenings. Onsen in Hakone. Flight 22:15, hand luggage only.\n")
(w/"old-notes.txt").write_text("nothing important\n")
(w/"menu.txt").write_text("Espresso 2.20\nFlat white 3.40\nCarrot cake 4.10\nToast with avocado 6.50\nSoup of the day 5.80\n")
t = b"BT /F1 18 Tf 72 700 Td (Contract between Dana Reyes and Omar Haddad) Tj ET"
o = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>", b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>", b"<< /Length %d >>\nstream\n%s\nendstream" % (len(t), t), b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
out, offs = b"%PDF-1.4\n", []
for i, x in enumerate(o, 1): offs.append(len(out)); out += b"%d 0 obj\n%s\nendobj\n" % (i, x)
p = len(out); out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % x for x in offs) + b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % p
(w/"contract.pdf").write_bytes(out)
