# 内容来源适配规范

这是维护者文档，普通用户无需执行任何步骤。0.10 只启用内置 B 站适配器，不加载任意第三方代码。下例仅演示内存材料，不会启用新平台、发起下载或写入数据库。

## 0.14 登录身份

扫码仅供本人在自有设备发起授权，网页登录接口不是第三方开放平台授权保证。不得从请求指定登录主机，不跟随返回的外部跳转，不在浏览器、日志或备份传递会话凭据。账号核对必须验证数字 UID 和历史访问权限；空历史是有效结果，接口失败、风控和身份不符必须区分。新增来源不得复用 B 站 UID 作为跨平台身份。

## 0.12 语音补充材料

音频不是观看记录。平台端只允许身份、时长与分集可核实的公开独立音轨；不传递用户 Cookie、不下载完整视频。上下文释放时删除音频。语音模块返回秒级 start/end、text，经校验后存为 asr-local；asr-bcut 为管理员单独授权的测试候选。取消和 ProviderStop 必须传播，不能重试、转交其他提供者或覆盖可信正文。接收方或授权范围变更须再次确认。

## 最小契约

```python
from gaze.core.media import AnalysisRequest, Materials, MediaIdentity, MediaMetadata, TextEvidence


class FixtureProvider:
    async def prepare(self, request: AnalysisRequest) -> Materials:
        if request.media.platform != 'fixture':
            raise ValueError('不支持的来源')
        return Materials(
            metadata=MediaMetadata(request.media, '测试课程', creator='示例', duration=120),
            transcript=TextEvidence(source='text', text='一段仅供测试的课程正文。' * 10),
        )


request = AnalysisRequest(MediaIdentity('fixture', 'lesson:42', 'part-1'))
```

实例只需符合 `MediaProvider.prepare` 协议，不必继承平台基类。将请求与适配器传给 `VideoAnalyzer.analyze(request, provider, llm)`，返回 `AnalysisResult`。生产模型必须由既有调用方注入；可运行的离线示例见[隔离测试](tests/test_media_analysis.py)。

## 输入和输出约定

| 对象 | 约定 |
| --- | --- |
| `MediaIdentity` | 平台名与外部 ID 非空，分集可选。大小写和平台规则由来源负责。不能用标题去重，不能把外部 ID 直接当作路径或命令 |
| `AnalysisRequest` | `force` 表示请求刷新；没有观看行为时不填 `watched_seconds`。不包含日期、Cookie 或模型密钥 |
| `MediaMetadata` | 必须返回请求对应的同一个标识；时长单位为秒，未知为 0；作者、简介、标签等只给分析需要的字段 |
| `TextEvidence` | 文字与来源、语言、备注；分段按时间升序，`start/end` 使用秒，`text` 为原文；无可信正文时使用空材料，不用简介冒充字幕 |
| `FrameSource` | 可省略。传取帧器、经适配器验证的键和受控缓存目录。仅在引擎决定采样后才执行取图，不应重复消耗网络或模型预算 |
| `AnalysisResult` | 规范化材料、视觉结果与总结。结果是否保存、写到哪里、是否关联日报由业务入口决定 |

### 准备材料的顺序

1. 校验来源、账号权限、媒体 ID 和分集。响应有可验证标识时，拒绝冲突；区分权限不足、确实没有字幕、服务不可用与平台要求停止。
2. 读取来源自己的有效缓存。明确过期、强制刷新和失败行为；同一天多条视频并发时不要共享“最后一次字幕”之类的状态。
3. 按来源规则取现成正文，调用通用质量检查。时间轴错误先尝试其他可信材料。不要将片段开始时间与整片总长、已观看秒数混为一谈。
4. 如需外部转写，遵守已经启用的设置和授权边界。新增第三方上传必须经过用户明确选择；临时文件要有大小限制、超时与退出清理。
5. 返回材料即可。不能自动创建观看历史、生成日报或推送。需要历史同步时另行设计独立能力，不能把提交链接等同于观看。

## 现有 B 站边界

`BilibiliProvider` 组合现有客户端、字幕服务、音频来源和画面来源。历史事件仅为可选的标题、作者、时长及平台 ID 后备信息，传入时必须和请求匹配。0.11 的 Schema 3 已能独立保存不同来源和分集；`request_bvid` 仍拒绝当前采集入口无法正确解析的其他来源和显式分集，不能丢掉 `part_id` 或假装能获取指定分集。

## 准入测试

- 不含 BV、Cookie 和观看记录的测试来源能走真实总结流程，模型使用本地替身。输入标识不符必须在模型调用前失败。
- 检验可靠文字、超长错轨、无正文无图片、取图失败、平台停止、并发串用、临时文件清理和日志脱敏。
- 按请求核对模型用量，缓存命中不应触发新推理；观看条数、时长、完播率和趋势不得因单纯分析而增加。
- 第二个平台落库前，先明确同 ID 不同来源、同视频多分集、私有服务实例、旧备份导入和回滚。没有这些保障时只允许隔离测试，不注册到正式入口。
