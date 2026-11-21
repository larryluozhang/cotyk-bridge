"""tomllib 兼容层：py>=3.11 用标准库，py<3.11 退化 tomli；
两者皆缺时提供报错桩——保证依赖本模块的 backend/cli_config 在旧解释器
上仍可导入（TOMLDecodeError 继承 ValueError，调用方 except 子句不受影响）。"""
try:
    import tomllib  # py>=3.11
except ImportError:  # pragma: no cover - py<3.11
    try:
        import tomli as tomllib  # type: ignore
    except ImportError:
        class _TomlStub:
            class TOMLDecodeError(ValueError):
                pass

            @staticmethod
            def loads(*args, **kwargs):
                raise ValueError(
                    "tomllib/tomli 不可用（py<3.11 需安装 tomli）")

        tomllib = _TomlStub()  # type: ignore
