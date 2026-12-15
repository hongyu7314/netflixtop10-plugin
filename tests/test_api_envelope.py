"""离线单测：插件 API 返回信封必须匹配 MoviePilot V3 前端的严格校验。

背景（v1.1.22 修的问题）：
    MP V3 前端请求层（main-*.js 的响应拦截器）会校验响应信封，等价于：

        function FD(e){
          const keys = Object.keys(e);
          return !(keys.length !== 3 || !keys.every(k => k==="success"||k==="message"||k==="data"))
                 && typeof e.success === "boolean"
                 && typeof e.message === "string"
                 && "data" in e;
        }

    不满足就 reject，并弹出「服务器返回了无效响应」（用户侧体感就是“服务器返回无响应”）。
    老版本 switch_region() 返回 {"success":True,"message":"已切换至 …"} —— 缺 data，
    所以点「切换地区」会弹错，但后台其实已经切换成功（数据是对的，只是提示报错）。

这里把「信封必须恰好是 success/message/data 三键」固化成用例。
"""
import re
import sys
import textwrap

ROOT = "C:/Users/73142/WorkBuddy/2026-09-12-22-06-21/netflix-plugin-staging"
SRC = f"{ROOT}/plugins.v3/netflixtop10/__init__.py"
text = open(SRC, encoding="utf-8").read()

failures = []


def ok(label, cond, extra=""):
    print(f"{'OK  ' if cond else 'FAIL'} {label}{(' — ' + extra) if extra else ''}")
    if not cond:
        failures.append(label)


# ─── 抽出 _api_resp，离线执行 ───
m = re.search(
    r"    @staticmethod\n    def _api_resp\(.*?\n(?=    def )",
    text, re.S,
)
assert m, "未能从 __init__.py 抽出 _api_resp（是不是被改名/删掉了？）"
src = textwrap.dedent(m.group(0)).replace("@staticmethod\n", "")
ns = {"Any": object}
exec(src, ns)
api_resp = ns["_api_resp"]


def fd(e):
    """与前端拦截器 FD() 等价的信封校验。"""
    if not isinstance(e, dict):
        return False
    keys = set(e.keys())
    if len(keys) != 3 or not keys <= {"success", "message", "data"}:
        return False
    return isinstance(e.get("success"), bool) and isinstance(e.get("message"), str) and "data" in e


# --- 1) _api_resp 的产物必须稳定通过前端 FD() 校验 ---
for args in [(True, "已切换至 美国"), (False, "API密钥错误"), (True, ""), (True, "x", {"scope": "us"}), (False, None)]:
    r = api_resp(*args)
    ok(f"_api_resp{args} 通过前端信封校验", fd(r), str(r))
    ok(f"_api_resp{args} 键恰好为 success/message/data", set(r.keys()) == {"success", "message", "data"})

ok("data 缺省时为 {}", api_resp(True, "x")["data"] == {})
ok("data 传入时原样保留", api_resp(True, "x", {"k": 1})["data"] == {"k": 1})
ok("message 为 None 时转成空串", api_resp(True, None)["message"] == "")

# --- 2) 接口实现里不许再出现手写的裸 return（只带 success+message 的旧写法） ---
rest = text.replace(m.group(0), "")  # 去掉 _api_resp 自身，它就是那个唯一合法的手写 return
ok("源码中已无手写 return {\"success\" ...} 裸字典（必须走 _api_resp）",
   'return {"success"' not in rest and "return {'success'" not in rest)
ok("所有接口端点都在用 _api_resp",
   all(fn in text for fn in ("self._api_resp(", ))
   and text.count("self._api_resp(") >= 12)

# --- 3) 老写法确实会被前端拒绝（固化“为什么必须三键”） ---
legacy = {"success": True, "message": "已切换至 全球，稍后刷新页面查看"}
ok("旧写法（缺 data）会被前端判定为无效响应", not fd(legacy))
ok("旧写法 get-cache（缺 message）也会被判定为无效响应",
   not fd({"success": True, "data": {"rows": [], "total": 0}}))

print()
if failures:
    print(f"{len(failures)} 个用例失败：{failures}")
    sys.exit(1)
print("全部用例通过")
