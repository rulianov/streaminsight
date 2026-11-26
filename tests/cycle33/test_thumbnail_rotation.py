"""Overview previews: every eligible card gets its turn (the old loop restarted at the top of the list and served only the first four)."""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "src/streamscope/static/app.js"


class ThumbnailRotation(unittest.TestCase):
    def setUp(self):
        self.src = APP.read_text()

    def test_least_recently_tried_first(self):
        body = self.src[self.src.index("async function refreshThumbnails"):]
        body = body[:body.index("async function openStreamDetails")]
        self.assertIn("thumbnailTried", body)
        self.assertIn(".sort(", body)
        self.assertIn("THUMBNAIL_REFRESH_MS", body)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_rotation_reaches_all_cards(self):
        m = re.search(r"async function refreshThumbnails\(\) \{.*?\n\}\n", self.src, re.S)
        js = """
const thumbnailBusy=new Set(),thumbnailTried=new Map(),thumbnailUrls=new Map();
const THUMBNAIL_SLOTS=4,THUMBNAIL_REFRESH_MS=4000;
const document={hidden:false}; const $=()=>({classList:{contains:()=>true}}); const $$=()=>[];
const state={streams:Array.from({length:14},(_,i)=>({id:'s'+i,status:'running',thumbnail:{eligible:true}}))};
const seen=new Set(); let t=1e6; Date.now=()=>t;
globalThis.fetch=(u)=>{seen.add(u);return new Promise(()=>{});}; // never answers: slots stay busy
globalThis.AbortController=class{constructor(){this.signal={}}abort(){}};
""" + m.group(0) + """
(async()=>{
  for(let i=0;i<20;i++){ await refreshThumbnails(); thumbnailBusy.clear(); t+=1000; }
  console.log(seen.size); process.exit(0);
})();
"""
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "14", out.stderr)


if __name__ == "__main__":
    unittest.main()
