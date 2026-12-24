"""B站每日观看总结。

模块划分：

    config      配置加载（TOML + 环境变量覆盖）
    core        通用媒体契约与字幕质量规则
    providers   来源适配与旧缓存兼容
    services    不依赖观看记录的单条分析
    store       SQLite 持久层（幂等、可断点续跑）
    fetch       哔哩哔哩接口访问（历史记录 / 视频详情 / 字幕 / WBI 签名）
    transcript  正文获取与转写兜底（本地 faster-whisper / 云端 ASR）
    vision      采样理解（抽帧 + 多模态模型 + 字幕时间轴对齐）
    llm         OpenAI 兼容客户端（重试、限流、结构化输出）
    summarize   单视频总结管线
    digest      当日整体分析与跨日趋势
    render      Markdown / HTML 日报渲染
    service     编排：抓取 → 逐条总结 → 汇总 → 输出
    cli         命令行入口
"""

__version__ = "0.13.10"
