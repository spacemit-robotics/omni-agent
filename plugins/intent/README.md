# Intent 判断服务

选择 `intent` 后，启动器通过独立进程加载 Model Zoo 的 `spacemit_intent`，通过 [judge/1](../../contracts/judge/README.md) 接收快脑的选择题。只运行核心时无需安装推理库。加载或校验失败时进程退出，禁止回退到其他模型。

## 准备 SDK 和模型

在 K3 上构建 Robotics 的 `components/model_zoo/intent`，或使用包含它的整机 target。
判断进程需要匹配的 Python 版本、系统 ONNX Runtime 和已验证支持该模型的 SpaceMiT EP。
在 SDK 根目录可以这样检查本次构建的模块。

```bash
pyver=$(python3 -c 'import sys; print("python%d.%d" % sys.version_info[:2])')
export PYTHONPATH="$PWD/output/staging/lib/$pyver/site-packages${PYTHONPATH:+:$PYTHONPATH}"
python3 -c 'import spacemit_intent; print(spacemit_intent.__file__)'
```

正式安装时把对应的 Python 包放到判断进程可导入的位置。
检查 `spacemit_intent/model_manifest.json` 中的版本、下载地址、文件大小和 SHA256。
使用官方模型时，按同一版本的 [Intent 组件](https://github.com/spacemit-com/model-zoo-intent) 说明下载并校验压缩包，在独立目录解压。
使用微调模型时保留训练导出时的权重、分词器、配置、图对应的 EP 参数和校验清单，另建目录。两种模型单独验收，不要混用文件。

## 在接入本体前验证

下例要求 Omni Agent 已安装，`MODEL_DIR` 指向校验过的模型目录。预热只在本进程内运行，不连接机器人。

```bash
python3 -m omni_agent.plugins.intent --check --engine laya \
    --model-dir "${MODEL_DIR:?请指定已校验的本地模型目录}" --threads 2 --pad-multiple 16
```

确认引擎、模型和现场用例通过后，再填写 `robot.toml`。示例路径仅用于官方模型。

```toml
[plugins.judge]
provider = "intent"
model_dir = "/var/lib/omni-agent/models/laya-multilingual-v1"
model_id = "laya-multilingual-v1"
engine = "laya"
threads = 2
pad_multiple = 16
```

`omni-agent check` 做静态校验。这里的 `model_dir` 必填，插件不自动下载默认模型。引擎加载或预热失败时，判断进程返回非零并且不开放套接字。快脑拿不到判断结果时按原有规则和语法处理。

Intent SDK 0.1.2 起可用 `python3 -m spacemit_intent.models` 列出当前构建支持的发布包。追加模型 ID 和 `--root /var/lib/omni-agent/models` 可预先下载并校验。插件配置中的可选 `model_id` 会在每次加载前用 SDK 清单复核文件，检查失败时不会回退到其他权重。独立检查插件时传入同一个 `--model-id`。没有登记的自有模型仍可只指定 `model_dir`。模型选择由整机配置负责。

判断服务的 `hello` 和 `status` 保留引擎上报的 `model`。配置并校验了 `model_id` 时，还会返回该发布包 ID。例如使用 Go2 微调包时，`model` 可以是 `laya-rl-agent`，`model_id` 为 `laya-go2-pilot-q-v1`。
