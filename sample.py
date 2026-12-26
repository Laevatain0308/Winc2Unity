"""macOS process tree RSS (MiB) and CPU percent. No arguments or file contents logged."""
import subprocess, time, sys, csv
from pathlib import Path
def sample():
    rows = {}
    for line in subprocess.check_output(["/bin/ps","-axo","pid=,ppid=,rss=,%cpu=,comm="], text=True).splitlines():
        pid,parent,rss,cpu,name = line.split(None,4)
        rows[int(pid)] = int(parent), int(rss)/1024, float(cpu), name
    for app in ["winc", "Rider"]:
        roots = {pid for pid,(*_,name) in rows.items() if name.lower().endswith(f"/{app.lower()}.app/contents/macos/{app.lower()}")}
        ids = roots.copy()
        while True:
            more = {pid for pid,(parent,*_) in rows.items() if parent in ids} - ids
            if not more: break
            ids |= more
        yield app,round(sum(rows[i][1] for i in ids),1),round(sum(rows[i][2] for i in ids),1), '|'.join(f"{Path(rows[i][3]).name}={rows[i][1]:.1f}" for i in sorted(ids))
if __name__ == '__main__':
    w = csv.writer(sys.stdout)
    w.writerow(['time','app','rss_mib','cpu_percent','members_mib'])
    for i in range(int(sys.argv[1]) if len(sys.argv)>1 else 1):
        if i: time.sleep(1)
        for row in sample(): w.writerow([time.strftime('%H:%M:%S'),*row])
        sys.stdout.flush()
