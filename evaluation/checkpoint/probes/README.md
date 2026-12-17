# 页级诊断公共组件

[guest 探针](probe.c) 和 [stream](stream.py) 定义页事件与格式。[state](state.py) 处理页的生命周期，[sources](sources.py) 解析封存层的来源。跨代以文件标识、代次和逻辑偏移对齐。原始 GPA、扇区、页内容只保留在私有目录。

现行短图的冻结与块提交探针见 [next_io.c](../../setup/next_io.c)，按页核验见 [checkpoint](../README.md)。两种探针的分母、时间窗口和版本不同。
