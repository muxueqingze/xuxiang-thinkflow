# 待发布改动

当前发布版本为 [0.10.3](release-0.10.3.md)。后续面向用户的改动在此记录。

- DeepSeek V4.1 的 OpenAI 兼容网关若将完整的标准 DSML 调用批次放进正文，ThinkFlow 可按本轮声明的原生工具执行并回传结果。纯文本协议下，模型仅在思考中列出调用再声称完成时，会要求按既有协议继续。感谢 @x1051445024 的现场样例与复现。[#13](https://github.com/muxueqingze/xuxiang-thinkflow/pull/13)
