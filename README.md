# my-openvpn

单文件 Python CLI，用于在阿里云自动化部署 OpenVPN ECS，并用 target 管理多套本地环境。

## 依赖

- `python3`
- `aliyun` CLI
- `ssh`, `scp`, `ssh-keygen`

## 使用

```bash
cd /Users/zxw/Documents/codex/my-openvpn
chmod +x my_openvpn.py
```

### 1) 初始化 target

```bash
./my_openvpn.py init
```

默认行为：

- `--target` 不传时默认 `default`
- `--instance-type` 不传时默认 `ecs.e-c2m1.large`（之前日本环境规格）
- `--region-id` 不传时，会交互展示海外 region 列表供选择
- `ALIYUN_PROFILE` 固定使用 `my-openvpn`（全局硬编码，与 target 解耦）

也可以显式指定：

```bash
./my_openvpn.py init --target hk --region-id cn-hongkong --instance-type ecs.e4.small
```

### 2) target 管理

```bash
./my_openvpn.py list
./my_openvpn.py show                # 默认看 default
./my_openvpn.py show --target hk
./my_openvpn.py use                 # 默认设为 default
./my_openvpn.py use --target hk
```

### 3) 运维命令

```bash
./my_openvpn.py up                  # 默认作用于 default
./my_openvpn.py check
./my_openvpn.py fetch --client-names macbook,iphone,ipad
./my_openvpn.py down                # ECS 停机（保留云资源）
./my_openvpn.py clean               # 删除该 target 的阿里云资源
./my_openvpn.py down --yes          # 跳过确认（自动化场景）
./my_openvpn.py clean --yes         # 跳过确认（自动化场景）
```

指定 target：

```bash
./my_openvpn.py up --target hk
./my_openvpn.py check --target hk
./my_openvpn.py fetch --target hk --client-names macbook,iphone
./my_openvpn.py down --target hk    # 只停机
./my_openvpn.py clean --target hk
```

## 规则

- `up/check/fetch/down/clean/rebuild` 都必须关联 target。
- 阿里云登录 profile 固定为 `my-openvpn`（不再按 target 分别配置）。
- `down` 只停 ECS，不删除 VPC/EIP/安全组等。
- `down` 和 `clean` 执行前会要求输入确认（可用 `--yes` 跳过）。
- `clean` 才会删除该 target 的阿里云资源（`destroy` 是 `clean` 别名），并删除本地 `targets/<target>/` 目录。
- 若 `clean` 过程中云资源删除不完整，会保留 `targets/<target>/` 目录与 state，便于重试，不会丢失上下文。
- 不允许在运维命令直传 `--config / --region-id / --stack-name`（统一从 target 配置读取）。
- 部署前会先按 `instance_type` 检查可用区与库存，再创建资源。
- 创建 ECS 时系统盘类别默认 `cloud_efficiency`，并按低成本优先顺序自动回退：`cloud_efficiency -> cloud -> cloud_essd_entry -> cloud_ssd -> cloud_essd -> cloud_auto -> provider default`。
- `init` 是幂等的：target 已存在时会直接复用，不会重复初始化。

## 路径

- target 配置：`targets/<target>/config.env`
- 资源状态：`targets/<target>/state/resources.json`
- SSH 密钥：`targets/<target>/ssh/`
- 客户端文件：`targets/<target>/out/*.ovpn`
- 旧版目录结构（`targets/*.env`、`state/*`、`out/*`）会在命令执行时自动迁移到新结构。

## 帮助

```bash
./my_openvpn.py --help
./my_openvpn.py init --help
./my_openvpn.py up --help
```
