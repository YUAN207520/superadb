"""CLI 子命令包。

每个模块暴露一个 register(subparsers) 函数，把子命令挂到主解析器上。
子命令实现只依赖 app.core（服务与模型）与 app.cli.runtime，
绝不导入 app.presentation，保证无 GUI 依赖。
"""
