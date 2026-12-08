# Coding Agent Harness · 面试深挖交互式教学手册

本文件夹为独立离线可交互教学站点，围绕本仓库 `src/coding_harness` 的真实源码与实测基线，按 **8 大高频面试章节** 组织。

## 打开方式

- **最简单方式**：直接双击 [`index.html`](./index.html) 即可在 Edge / Chrome / Firefox 中本地打开（纯静态经典脚本架构，无 `file://` CORS 报错，无外网 CDN 依赖）。
- 也可以在仓库目录用任意静态服务器预览，例如 `python -m http.server 8765 -d tutorial`。

## 章节目录

1. **第 01 章：全局分层架构与核心控制环**（`Application` / `AgentLoop` / `ActiveClock` / 并发只读与写屏障）
2. **第 02 章：流式协议解析、多供应商适配与账本级预算控制**（OpenAI & Anthropic 双流 / `collect_turn` / `plan_turn` 美元与 Token 钳制）
3. **第 03 章：上下文治理、96.58% KV Cache 命中率与 Prefix Pinning**（65% 滞回水位 / 压缩边界 Masking / 双路径摘要）
4. **第 04 章：工具工程学：三层容错编辑、3 阶段 Hooks 与代码智能**（三层唯一匹配 / `Pre/Post/StopHook` / AST `repo_map` / `search` 归一化）
5. **第 05 章：生产级安全边界：Docker 沙箱、SO_PEERCRED 与指纹审批**（零外网容器 / `PPID==0` 双向认证 / 一次性审批绑定）
6. **第 06 章：SQLite Schema 7 事务状态机、崩溃恢复与原子回写/回滚**（`RECOVERY_REQUIRED` / `observation_hash` / WAL 级 Apply & Rollback / OTLP 脱敏追踪）
7. **第 07 章：隔离卷 Subagent 编排、补丁合并与 MCP 延迟加载治理**（克隆卷三方冲突合并 / `parent_follow_up_room` / `search_tools` 与凭据脱敏）
8. **第 08 章：评测防作弊、SWE-bench 28 题对照、消融实验与轨迹归因闭环**（反作弊 `DockerGrader` / 28 题 vs `pi 1.5.2` / 8 题消融 62.5% / 11 类失败归因）

## 内置互动功能

- **8 张可点击交互式架构图**：点击模块即显示真实源码文件、核心职责与面试高频追问。
- **8 个可动手玩机制模拟器**：并发写屏障调度器、Token/美元预留钳制计算器、KV Cache 滞回压缩仿真器、三层编辑匹配演练场、红蓝攻防推演器、崩溃状态机推演器、Subagent 冲突合并演练、SWE-bench 对比看板与轨迹归因决策树。
- **30 道高频面试题 + 连环追问 + 模拟面试抽卡模式（带计时器）+ 随堂自测 + 本地进度与笔记持久化**。
