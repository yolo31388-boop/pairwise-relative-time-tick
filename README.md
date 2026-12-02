# pairwise-relative-time-tick

## 领域

应用开发

## 主题

相对时间刷新与跨日重算

## 说明

刷新按全局时钟、跨日按日期边界重算、时区按会话时区归一。

## 目录

- `web/__init__.py`
- `web/reltime.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_reltime.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
