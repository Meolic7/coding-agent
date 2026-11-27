# 项目技能

把技能放在桌面选中的项目目录下。每个技能使用一个小写英文目录名，可以包含数字和连字符。目录名与 `name` 相同。

```text
.agents/skills/browser-acceptance/SKILL.md
```

```markdown
---
name: browser-acceptance
description: 用真实浏览器验收页面交互和刷新后的状态持久化。
---

在同一个浏览器上下文中完成操作和刷新，再按标题定位刚才创建的记录。逐项报告观察到的状态。
```

新任务从导入的工作区发现技能，会话续聊时也会看到继承补丁里的技能。模型首先看到名称、描述和路径，按任务需要用 `read_file` 读取正文。可将额外资料、脚本或素材放在技能目录的 `references/`、`scripts/`、`assets/` 中，正文用相对路径引用它们。

输入「请验收页面新增、勾选和刷新后的状态」可让模型按描述选择。输入「用 $browser-acceptance 验收这个页面」可直接点名。要把某个技能设为仅点名时展示，在它的 `agents/openai.yaml` 中加入以下配置。

```yaml
policy:
  allow_implicit_invocation: false
```

轨迹中的「发现项目技能」列出本次扫描结果。模型成功读到技能正文后，对应工具调用所在的轮次会出现「读取技能」，并标出「按需读取」或「点名调用」。
