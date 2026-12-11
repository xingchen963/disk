# DiskRescue 分区表只读实机测试手册

## 目的
在真实物理磁盘上验证 GPT 与 MBR/EBR 的识别结果。第一轮只验证读取与显示，不执行任何磁盘写入操作。

## 测试前提
1. 选择一块非系统盘、可暂时断开使用的外接 HDD/SSD/U 盘。
2. 重要数据必须另有备份。测试程序本阶段只读，但不要把唯一数据副本作为测试对象。
3. 记下设备型号、序列号、容量和 Windows 磁盘编号。不要只靠盘符判断目标设备。
4. 以管理员身份运行 DiskRescue，确保 Windows 允许读取物理磁盘扇区。
5. 第一轮不要点击创建、删除、格式化、合并、分拆、复制、扩容、移动、修复或应用操作。

## Windows 基准信息
在 PowerShell 中运行以下只读命令，先记录目标磁盘身份：

```powershell
Get-Disk | Format-Table Number, FriendlyName, SerialNumber, Size, PartitionStyle, LogicalSectorSize, PhysicalSectorSize, IsOffline, IsReadOnly -AutoSize
```

把 N 替换成目标磁盘编号，记录 Windows 识别的分区清单：

```powershell
Get-Partition -DiskNumber N |
  Sort-Object PartitionNumber |
  Format-Table PartitionNumber, DriveLetter, Offset, Size, Type, MbrType, GptType -AutoSize
```

这些命令只查询 Windows 存储信息，不修改磁盘。

## 测试顺序
### A. GPT 磁盘
1. 在 DiskRescue 中选择与型号、序列号、容量完全一致的物理磁盘。
2. 确认分区样式显示 GPT。
3. 对照 PowerShell 清单，逐项核对分区编号、Offset、Size、分区类型和盘符。
4. 在主界面分区说明区域或“分区管理”工作台底部，查看“原始分区表几何校验”状态及警告摘要。GPT 状态应反映主表 CRC、备份表 CRC、分区项 CRC、主备一致性和保护 MBR 的检查结果。
5. 正常磁盘应显示“已验证”；异常、备份表缺失或无法读取时必须显示“未验证”及具体警告。

### B. MBR 磁盘
1. 选择一块已有 MBR 分区表的非系统测试盘。
2. 核对最多 4 个主分区槽位，确认分区编号与原始表槽位一致。
3. 若有扩展分区，确认扩展分区容器范围正确。
4. 若有逻辑分区，核对逻辑分区编号、偏移和容量；逻辑分区应从 5 开始编号。
5. 在分区表验证状态及警告中检查 EBR 链结果；EBR 记录数量和元数据保留范围由解析结果返回，异常链必须显示警告。
6. 无扩展分区的 MBR 磁盘也必须正确识别。

### C. 设备重新连接
1. 关闭 DiskRescue 对该磁盘的查看窗口。
2. 使用 Windows“安全删除硬件”弹出外接设备。
3. 重新连接设备，确认程序显示的型号、序列号和容量没有串盘。
4. 再次核对分区清单。

## 通过标准
- 磁盘型号、序列号、容量和磁盘编号对应正确。
- 分区样式正确，分区数量和顺序一致。
- 每个分区的 Offset 与 Size 和 Windows 基准一致；出现差异时必须先解释，不得继续任何写入测试。
- MBR 主分区与逻辑分区均完整显示；扩展分区容器不应被误显示为普通数据分区。
- 主/备份 GPT 或 EBR 链存在异常时，程序必须降级为未验证状态并明确警告。
- 读取失败、设备断开或设备身份变化时不得沿用旧磁盘数据。

## 结果回传
请提供：
- Windows 的 Get-Disk 和 Get-Partition 输出。
- DiskRescue 里目标磁盘的完整分区列表截图。
- 若有警告，提供警告原文。
- 测试盘的分区样式、容量、逻辑扇区大小及是否包含逻辑分区。

**本轮实机测试只验证读取。不要在真实数据盘上测试分区写入或修复。**
