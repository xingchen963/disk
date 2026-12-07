# Partition Manager 模块规划与实施基线

## 目标
在现有 DiskRescue 上建立独立分区管理子系统，支持多分区表、多文件系统和多操作系统。与 SMART、文件浏览器和 HFS+ 目录读取解耦，使用统一模型和平台后端。

## 功能范围
- 分区表：GPT（主/备份头、CRC32、GUID、属性）、MBR（主/扩展/逻辑、EBR）、APM；后续 BSD Disklabel、Solaris VTOC、SGI DVH、AIX、Amiga RDB、PC-98。
- 异常结构：Hybrid MBR/GPT、主备表不一致、损坏或截断分区表、重叠/越界、未知格式。
- 操作：创建、删除、合并、复制、移动、调整大小、格式化、类型/标签/属性修改、盘符/挂载点管理。
- 保护：分区表备份/恢复/比较、GPT/MBR 修复、丢失分区搜索、整盘与分区镜像/克隆、校验。
- 平台：Windows 10/11 首发；Linux、macOS、BSD、Solaris 独立设备后端。

## 合并语义
原位合并只适用于相邻分区，且必须有受支持的文件系统 shrink/move/expand 实现。跨文件系统或非相邻分区应采用文件级迁移，不能称为无损合并。任何执行前均需数据备份、容量检查和目标确认。

## 复制语义
区分块级分区克隆和文件级迁移。必须验证源/目标大小、文件系统支持、UUID/卷标冲突；禁止源/目标范围重叠。

## 架构
- models.py：统一磁盘、分区表、分区和空闲范围模型。
- operations.py：纯规划逻辑。
- validator.py：范围、对齐、重叠、格式规则检查。
- transaction.py：设备身份复验、备份、分阶段写入、读回校验。
- tables/：各分区表解析和序列化。
- filesystems/：检查、格式化、resize、clone 后端。
- backends/：Windows、Linux、macOS、BSD 原生设备和卷管理。
- backup/、recovery/、ui/：备份恢复、丢失分区搜索、操作工作台。

## 安全原则
1. 默认只读，所有写入进入待执行队列。
2. 写入前重新确认设备身份与布局指纹，设备变化则取消。
3. 先备份分区表及相关元数据。
4. 校验所有范围、对齐、重叠、分区表限制和整数边界。
5. 写入时锁定设备；被占用或系统启动盘默认禁止改动。
6. 写后读回校验并报告阶段性结果；未经验证不得宣称可回滚。
7. 不稳定磁盘先镜像，不在原盘反复扫描或写入。
8. 危险写入先经过内存镜像和虚拟磁盘集成测试。

## 当前首阶段交付
只实现统一模型、字节级几何校验和创建/删除/合并/复制/扩容计划；不接真实磁盘写入。任何没有对应分区表/文件系统/平台后端的操作必须明确阻止。


## Partition action catalogue and semantics
The partition workspace exposes these planned actions, grouped by purpose. Until a tested backend is available, buttons are intentionally disabled:
- **Layout:** 保存分区 (apply/commit queued changes), 快速分区 (apply a preset layout), 建新分区, 删除分区, 合并分区, 分拆分区, 扩容分区.
- **Data:** 格式化分区, 复制分区, 备份分区.
- **Properties and maintenance:** 隐藏/取消隐藏分区, 修改分区参数, 设置卷标及序列号, 备份分区表, 修复分区表.

Important distinctions:
- “保存分区” commits a reviewed operation queue to disk; it is not a file-save command.
- “备份分区” stores partition contents (image/backup); “备份分区表” stores only partition-table metadata.
- “快速分区” is a preset partition-layout workflow, not quick-format.
- “合并分区” may be an in-place filesystem-aware merge only for supported adjacent layouts; otherwise it must be a clearly labelled data-migration workflow.
- “分拆分区” requires filesystem shrinking before the partition-table boundary is reduced.
- “设置卷标及序列号” changes filesystem volume metadata, not the physical disk's hardware serial number.
