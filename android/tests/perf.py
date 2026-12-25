import sqlite3,random,time,sys
def make(path,turns):
    db=sqlite3.connect(path);c=db.cursor()
    c.executescript("""CREATE TABLE sessions(_id INTEGER PRIMARY KEY AUTOINCREMENT,route TEXT NOT NULL,started_at INTEGER NOT NULL,last_activity INTEGER NOT NULL,char_count INTEGER NOT NULL DEFAULT 0,previous_session_id INTEGER NOT NULL DEFAULT -1,channel_id INTEGER NOT NULL DEFAULT 1);
CREATE TABLE messages(_id INTEGER PRIMARY KEY AUTOINCREMENT,session_id INTEGER NOT NULL,turn_id TEXT NOT NULL,role TEXT NOT NULL,route TEXT NOT NULL,content TEXT NOT NULL,created_at INTEGER NOT NULL);
CREATE INDEX messages_session_order ON messages(session_id,_id);CREATE INDEX messages_turn ON messages(turn_id);CREATE INDEX sessions_route_activity ON sessions(route,last_activity);
CREATE VIRTUAL TABLE messages_fts USING fts4(content,tokenize=unicode61);
CREATE TABLE channels(_id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,about TEXT NOT NULL,icon TEXT NOT NULL,read_up_to INTEGER NOT NULL DEFAULT 0);
CREATE TABLE android_metadata(locale TEXT);INSERT INTO android_metadata VALUES('en_US');PRAGMA user_version=2;""")
    R=random.Random(1);W="time plan build phone battery weather london laptop screen reply check email window music coffee train market price tomorrow travel report design voice channel answer".split()
    now=int(time.time()*1000);t=now-turns*3600_000//3
    for i,(n,a,ic) in enumerate([("Everything","Your main channel","layers"),("Work","Work things","work"),("Trips","Travel plans","travel"),("Home","Around the house","home")]):
        c.execute("INSERT INTO channels(name,about,icon) VALUES(?,?,?)",(n,a,ic))
    s=0
    for i in range(turns):
        if i%12==0:
            ch=1 if i>=turns-24 else R.choice([1,1,1,2,3,4])
            c.execute("INSERT INTO sessions(route,started_at,last_activity,channel_id) VALUES('openrouter',?,?,?)",(t,t,ch));s=c.lastrowid
        t+=1200_000 if i<turns-1 else 0
        for role,k in(("user",12),("assistant",45)):
            x=" ".join(R.choice(W) for _ in range(R.randint(k//2,k)))
            if role=="assistant" and i%3==0: x="**"+x[:20]+"** "+x+"\n\n- one item\n- see [the site](https://example.com/a)"
            c.execute("INSERT INTO messages(session_id,turn_id,role,route,content,created_at) VALUES(?,?,?,'openrouter',?,?)",(s,f"t{i:06d}-0000-0000-0000-000000000000",role,x,t))
            c.execute("INSERT INTO messages_fts(rowid,content) VALUES(?,?)",(c.lastrowid,x))
    c.execute("UPDATE channels SET read_up_to=(SELECT MAX(m._id) FROM messages m JOIN sessions s ON s._id=m.session_id WHERE s.channel_id=channels._id)")
    db.commit();return db


import os,re,statistics as st,subprocess
PKG="dev.horizon.voice";OUT="out";os.makedirs(OUT,exist_ok=True)
def adb(*a):
    r=subprocess.run(["adb",*a],capture_output=True,timeout=300);return r.stdout.decode(errors="replace")+r.stderr.decode(errors="replace")
def sh(c):return adb("shell",c)
def pid():return sh(f"pidof {PKG}").strip()
def cpu(p):
    f=sh(f"cat /proc/{p}/stat").rsplit(")",1)[1].split();return (int(f[11])+int(f[12]))*10
def switches(p):return int(re.search(r"^voluntary_ctxt_switches:\s*(\d+)",sh(f"cat /proc/{p}/status"),re.M).group(1))
def prefs(wake):
    x="<?xml version='1.0' encoding='utf-8' standalone='yes' ?><map><boolean name=\"asked_task_notifications\" value=\"true\"/>"+(f"<boolean name=\"wake_enabled\" value=\"true\"/>" if wake else "")+"</map>"
    open("settings.xml","w").write(x);sh(f"am force-stop {PKG}");adb("push","settings.xml","/data/local/tmp/settings.xml")
    sh(f"D=/data/data/{PKG}; O=$(stat -c %u $D); mkdir -p $D/shared_prefs $D/databases; cp /data/local/tmp/settings.xml $D/shared_prefs/settings.xml; chown -R $O:$O $D/shared_prefs $D/databases; restorecon -R $D")
def seed():
    if not os.path.exists("chat.db"):make("chat.db",3000).close()
    sh(f"am force-stop {PKG}");adb("push","chat.db","/data/local/tmp/chat.db")
    sh(f"D=/data/data/{PKG}; mkdir -p $D/databases; rm -f $D/databases/*; cp /data/local/tmp/chat.db $D/databases/arc_memory.db")
def start():
    sh(f"am force-stop {PKG}");time.sleep(.6)
    return int(re.search(r"TotalTime: (\d+)",sh(f"am start -W -n {PKG}/.MainActivity")).group(1))
def where(rid):
    for _ in range(5):
        sh("uiautomator dump /sdcard/ui.xml");m=re.search(r'resource-id="[^"]*/'+rid+r'"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',sh("cat /sdcard/ui.xml"))
        if m:x,y,X,Y=map(int,m.groups());return ((x+X)//2,(y+Y)//2)
        time.sleep(1)
    raise SystemExit("not on screen: "+rid)
def tap(rid):sh("input tap %d %d"%where(rid))
def frames():
    g=sh(f"dumpsys gfxinfo {PKG}");f=lambda k:int(re.search(k+r": (\d+)",g).group(1))
    return dict(frames=f("Total frames rendered"),p50=f("50th percentile"),p90=f("90th percentile"),p99=f("99th percentile"))
adb("root");adb("wait-for-device");time.sleep(2)
for k in("animator_duration_scale","window_animation_scale","transition_animation_scale"):sh(f"settings put global {k} 1")
sh("settings put global hide_error_dialogs 1");sh("input keyevent 82")
R={}
def note(v,k,x):R.setdefault(v,{}).setdefault(k,[]).append(x);print(v,k,x,flush=True)
V={"old":("apks/old.apk",0),"new debug":("apks/new-debug.apk",0),"new release":("apks/new-release.apk",0),"new release compiled":("apks/new-release.apk",1)}
for rnd in range(2):
    for v,(apk,aot) in V.items():
        print(adb("install","-r","-g",apk).strip()[-60:]);seed();prefs(False)
        if aot:print(sh(f"cmd package compile -m speed -f {PKG}"))
        start();time.sleep(2)
        for i in range(8):
            note(v,"start ms",start());time.sleep(1.5);p=pid();note(v,"cpu ms in first 1.5 s",cpu(p))
        time.sleep(1);m=sh(f"dumpsys meminfo {PKG}");note(v,"memory MB",round(int(re.search(r"TOTAL PSS:\s*(\d+)",m).group(1))/1024,1));note(v,"java heap MB",round(int(re.search(r"Java Heap:\s*(\d+)",m).group(1))/1024,1))
        time.sleep(5);sh(f"dumpsys gfxinfo {PKG} reset");c=cpu(p)
        for i in range(5):sh("input swipe 540 700 540 1700 120");time.sleep(.5);
        for i in range(5):sh("input swipe 540 1700 540 700 120");time.sleep(.5)
        note(v,"scroll cpu ms",cpu(p)-c)
        for k,x in frames().items():note(v,"scroll "+k,x)
        tap("message_input");time.sleep(2);sh("input text hello");time.sleep(.5);at=where("send_button");c=cpu(p)
        for i in range(4):
            if i:sh("input text hello")
            sh("input tap %d %d"%at);time.sleep(2.5)
        note(v,"4 messages cpu ms",cpu(p)-c)
        if rnd==0:open(f"{OUT}/{v.replace(' ','-')}.png","wb").write(subprocess.run(["adb","exec-out","screencap","-p"],capture_output=True).stdout)
        sh("input keyevent 3");prefs(True);start();time.sleep(6);sh("input keyevent 3");time.sleep(8);p=pid()
        note(v,"wake word running","WakeWordService" in sh(f"dumpsys activity services {PKG}"))
        c=cpu(p);s=switches(p);time.sleep(20);note(v,"wake word background cpu % of a core",round((cpu(p)-c)/200,1));note(v,"main thread wakeups in 20 s",switches(p)-s)
adb("install","-r","-g","apks/new-debug.apk");print(adb("install","-r","apks/test.apk"));adb("logcat","-c")
net=sh(f"am instrument -w -e class {PKG}.NetReuseTest {PKG}.test/android.test.InstrumentationTestRunner")+adb("logcat","-d","-s","NetReuse")
with open(f"{OUT}/report.md","w") as f:
    keys=list(R["old"]);f.write("| |"+"|".join(V)+"|\n|"+"---|"*(len(V)+1)+"\n")
    for k in keys:f.write(f"|{k}|"+"|".join(str(st.median(R[v][k])) if k in R[v] else "-" for v in V)+"|\n")
    f.write("\n```\n"+net+"\n```\n"+repr(R)+"\n")
