#!/usr/bin/env python3
"""按 docs/性能测试规划.md 的用例跑一遍采集，结果落 perf/results/*.json

用法：
  python3 tools/run_cases.py --base http://127.0.0.1:8099/ --commit abc1234 --tag baseline

说明：
- headless + swiftshader 下 fps 绝对值不可信（本机 2–3fps），只用于改前/改后相对对比；
- drawCalls / triangles / heap / decode / readback 是硬数据，可直接对比。
"""
import argparse
import asyncio
import json
import os
import time

from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = os.path.join(HERE, "perf", "results")
SAMPLE_MS = 6000


async def sample(pg, ms=SAMPLE_MS):
    await pg.evaluate("() => window.__perf && window.__perf.reset()")
    await pg.wait_for_timeout(ms)
    return await pg.evaluate("() => (window.__perf ? window.__perf.summary() : null)")


async def case_p01(pg):
    """冷启动进深空 + 默认宇航员"""
    return await sample(pg, 8000)


async def case_p02(pg):
    """四个主体各切一次，记第二次的缓存命中耗时"""
    out = {}
    for key in ["astronaut", "soldier", "robot", "mine1"]:
        await pg.evaluate("(k) => document.querySelector(`.subj-chip[data-subj='${k}']`).click()", key)
        await pg.wait_for_timeout(2500)
    await pg.evaluate("() => document.querySelector(`.subj-chip[data-subj='astronaut']`).click()")
    await pg.wait_for_timeout(1500)
    out["s"] = await sample(pg, 5000)
    return out["s"]


async def case_p03(pg):
    """五个环境依次切换"""
    for env in ["server", "corridor", "desert", "snow", "space"]:
        await pg.evaluate("(e) => document.querySelector(`.env-chip[data-env='${e}']`).click()", env)
        await pg.wait_for_timeout(700)
    return await sample(pg, 5000)


async def case_p04(pg):
    """景深开 f/1.4 ↔ 关 f/16"""
    await pg.evaluate("() => {const s=document.getElementById('fstop'); s.value=1.4; s.dispatchEvent(new Event('input'))}")
    await pg.wait_for_timeout(600)
    open_ = await sample(pg, 5000)
    await pg.evaluate("() => {const s=document.getElementById('fstop'); s.value=16; s.dispatchEvent(new Event('input'))}")
    await pg.wait_for_timeout(600)
    off = await sample(pg, 5000)
    return {"f14": open_, "f16": off}


async def case_p05(pg):
    """焦距 12→85 连续拖"""
    for v in range(12, 86, 6):
        await pg.evaluate("(v) => {const f=document.getElementById('focal'); f.value=v; f.dispatchEvent(new Event('input'))}", v)
        await pg.wait_for_timeout(120)
    return await sample(pg, 5000)


async def case_p06(pg):
    """自由模式拖摄像头绕场"""
    await pg.mouse.move(320, 330)
    await pg.mouse.down()
    for i in range(8):
        await pg.mouse.move(320 + i * 40, 330 + (i % 2) * 18, steps=4)
        await pg.wait_for_timeout(120)
    await pg.mouse.up()
    return await sample(pg, 5000)


async def case_p07(pg):
    """5 个关键帧（含焦距/光圈/主体位移）回放"""
    for i in range(5):
        await pg.evaluate(
            """(i) => {
              const f = document.getElementById('focal'); f.value = 24 + i * 12; f.dispatchEvent(new Event('input'));
              const s = document.getElementById('fstop'); s.value = 2 + i; s.dispatchEvent(new Event('input'));
              document.getElementById('btn-key').click();
            }""", i)
        # 挪主体：第 2 帧起往右前走
        if i >= 2:
            await pg.evaluate("(i) => { const p = window.__dbgPivot; }", i)
        await pg.wait_for_timeout(300)
    await pg.evaluate("() => document.getElementById('btn-play').click()")
    await pg.wait_for_timeout(3500)
    return await sample(pg, 5000)


async def case_p08(pg):
    """连播 3 轮看内存"""
    heap = []
    for _ in range(3):
        await pg.evaluate("() => document.getElementById('btn-play').click()")
        await pg.wait_for_timeout(4000)
        h = await pg.evaluate("() => performance.memory ? performance.memory.usedJSHeapSize/1048576 : null")
        heap.append(round(h, 1) if h else None)
    return {"heapAfterEach": heap}


async def case_p09(pg):
    """一次性导入 5 个本地 glb"""
    files = [
        os.path.join(os.path.dirname(HERE), "scene3d", "model", n)
        for n in ["astronaut.glb", "soldier.glb", "robot.glb", "mine1.glb", "mine1.glb"]
    ]
    files = [f for f in files if os.path.exists(f)]
    await pg.set_input_files("#file-input", files)
    await pg.wait_for_timeout(6000)
    return await sample(pg, 6000)


CASES = {
    "P0-01": case_p01,
    "P0-02": case_p02,
    "P0-03": case_p03,
    "P0-04": case_p04,
    "P0-05": case_p05,
    "P0-06": case_p06,
    "P0-07": case_p07,
    "P0-08": case_p08,
    "P0-09": case_p09,
}


async def run(base, commit, tag, only, port):
    os.makedirs(RESULTS, exist_ok=True)
    date = time.strftime("%Y%m%d")
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path="/usr/local/bin/chromium",
            args=["--no-sandbox", "--disable-gpu", "--use-gl=swiftshader", "--enable-unsafe-swiftshader"],
        )
        summary_all = {}
        for name, fn in CASES.items():
            if only and name not in only:
                continue
            pg = await browser.new_page(viewport={"width": 1440, "height": 820})
            errs = []
            pg.on("pageerror", lambda e: errs.append(str(e)))
            await pg.goto(base + "?perf=1")
            await pg.wait_for_timeout(6000)  # 等首帧 + 主体解码
            try:
                res = await fn(pg)
            except Exception as e:
                res = {"error": str(e)[:200]}
            size = await pg.evaluate("() => performance.getEntriesByType('resource').reduce((a,r)=>a+(r.transferSize||0),0)")
            await pg.close()

            rec = {
                "commit": commit,
                "tag": tag,
                "case": name,
                "tier": "headless-soft",
                "browser": "chromium/swiftshader",
                "viewport": "1440x820@1",
                "pageErrors": errs,
                "transferBytes": size,
                "result": res,
                "recordedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            path = os.path.join(RESULTS, "%s-%s-%s.json" % (date, commit, name))
            json.dump(rec, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
            fps = (res or {}).get("fps", {}) if isinstance(res, dict) else {}
            draw = (res or {}).get("draw", {}) if isinstance(res, dict) else {}
            print("%-6s p50=%5.1f p1=%5.1f jank=%4.1f%% calls=%3s tris=%7s heap=%5s err=%d" % (
                name, fps.get("p50", 0), fps.get("p1", 0),
                (res or {}).get("jankRate", 0) * 100 if isinstance(res, dict) else 0,
                draw.get("calls"), draw.get("triangles"),
                (res or {}).get("heapMB") if isinstance(res, dict) else None, len(errs)))
            summary_all[name] = rec
        await browser.close()

    agg = os.path.join(RESULTS, "%s-%s-%s.json" % (date, commit, tag))
    json.dump(summary_all, open(agg, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("→ " + agg)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8099/")
    ap.add_argument("--commit", default="local")
    ap.add_argument("--tag", default="baseline")
    ap.add_argument("--only", nargs="*")
    a = ap.parse_args()
    asyncio.run(run(a.base, a.commit, a.tag, a.only, a.base))
