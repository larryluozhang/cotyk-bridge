# cotyk-bridge

COTYK 桥：把本机的代码 CLI（Claude Code / Codex / Kimi Code）包装为 HTTP 微内核，供 [cotyk-ledger](https://github.com/larryluozhang/cotyk-ledger) 服务端远程驱使。

## 5 分钟启动

```bash
git clone https://github.com/larryluozhang/cotyk-bridge.git
cd cotyk-bridge
./install-bridge.sh        # 一键安装（依赖本机已装对应 CLI）
```

装完后在服务端管理台「添加桥」向导里登记地址与 token 即可。

## 关系

- 桥不存任务状态——状态全在服务端
- 一台机器可跑多个桥（不同端口对应不同 CLI）
