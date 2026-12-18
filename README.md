# xr-session-manager

实际控制器/头显会话的启动停止、数据转发与清理。


构建入口和依赖见下方；工程 Wiki/Blog 与跨仓库规划集中在 [openkylin-xr-docs](https://github.com/bitsk/openkylin-xr-docs)。

## 打包

`python3 tools/package.py --output /new/package`

src/ 导自已发布的 controller-production-runtime 会话包，integration/ 包含后续 present-offset 入口。需要另行提供 kernel、设备/跟踪/VR 组件和 vendor 运行库。打包命令不启动服务、不写设备；安装与候选选择仍按原有设备窗口和回退流程执行。

## openKylin 打包

本仓库包含独立的 `debian/` 配方。使用目标发行线的干净构建环境运行 `dpkg-buildpackage -us -uc -b`，预先准备 Build-Depends 和离线构建输入。包构建、目标系统安装和设备验收分别记录。

当前迁移不自动启用竞争采集、切换活动运行时或写设备启动分区；已有验证基线继续保留。

原厂 800 Hz direct IMU 路径要求 profile 的 `sdsp_listener` 显式指定既有
传感器文件服务的 `unit` 和原 `-R` 的 `root`，不能仅按进程名猜测所有权。
启动依次暂停 `sensor_consumers` 和该服务，确认 SDSP 文件描述符释放后，
由同一追踪监督器启动唯一监听器。退出按相反顺序恢复原活动、启用及 mask 状态。
会话临时 root 保留原 `sensors`、`socinfo`、`acdb` 映射，只将 `dsp/slpi`
连接到安装的 direct 运行库；不复制或公开每台设备的 registry 和标定。
`/etc` 中的服务通过本会话临时条件暂停，避免低优先级 runtime mask 失效。
未知 SDSP 所有者会中止启动；退出未释放所有权时保留暂停并报告恢复失败。

既有安装通过 `configure_install.py --profile /etc/xr/session.json --update-profile
--sdsp-listener-unit <已确认服务> --sdsp-registry-root <原服务的-R目录>` 原位迁移，
只更新 profile 并保留其所有者和权限。新建 capsule 时也可传入这两个参数；
源 profile 已有合法字段则直接保留。未指定已确认的服务及目录会在复制资产前失败。
随后运行 `configure_boot.py --profile /etc/xr/session.json --mode refresh`
刷新已有受管 boot unit，再执行 `systemctl daemon-reload`。`refresh` 不修改
enable/disable、默认 target 或原保存状态，也不启动、停止或重启会话。

现有会话入口保留已用系统的受控检查与显式参数。新发行版的路径、桌面单元和运行资源需在型号 profile 中配置并验证；包安装不将其视为已完成的一体机运行环境。


## 原生场景与可选手输入

会话管理器的程序安装到 `/usr/lib/xr/session-manager`。`xr-shell-session`
是独立的前台场景入口，继续由镜像/场景工具包维护在 `/usr/lib/xr/session`，
两个包不覆盖同一个文件。使用 `QIYU_VR_SESSION_PROFILE` 显式选择发行版与场景；
`configure_boot.py` 只更新启动选择，包安装不启动相机或 XR。

可选 `hand_tracking` 配置由同一个追踪监督器启动消费者，帧仍来自唯一的
头部采集所有者。选定的头部插件须给出绝对路径与 SHA-256，现有手柄配置
保持独立。监督器记录手服务状态，手服务异常释放输入，头部生产者继续运行。
正常退出先记录 shutdown 意图，按 systemd 依赖顺序停止手消费者和头采集；
终态检查服务 Result 与退出码，避免把正常的依赖停机记为手服务故障。

## 交互与透视控制

现有追踪监督器提供 `/run/xr-session/controls.sock` 的 seqpacket 控制接口，核对对端身份后接受活动账户的偏好修改。`xr-session controls get` 读取状态；`xr-session controls set input_mode auto` 选择 `auto`、`controllers` 或 `hands`。`hand_tracking_enabled`、`passthrough_enabled`、`double_tap_enabled` 接受 JSON 布尔值。偏好保存在 `/etc/xr/session-controls.json`，发布状态在 `/run/xr-session/controls.json`。

手势识别默认关闭。选择手势模式会启用手势 DSP。在自动模式中可以手动开启手势识别用于自动切换。切到纯手柄模式会停止手势 DSP，返回自动模式时遵循已保存的手势开关。手势服务状态以 `hand_service_started` 为准。头部跟踪保留共享相机所有权。透视应由运行时合成，相机由共同生产者统一管理。当前原生 MIX 运行时只提供 OPAQUE，故新版本报告透视和双敲透视不可用；不再因相机配置文件存在就声明支持。双敲开关打开时订阅既有头部 IMU 数据流，关闭或透视服务失效时释放该订阅，转发器允许 root 会话消费者和活动桌面账户。`double_tap_ready` 和 `double_tap_imu_samples` 区分开关状态与实际数据到达。默认关闭，阈值仍需真人验证。配置可用、源画面到达、渲染生效是不同状态，控制中心显示实际观察到的状态。

## Recording storage policy

Normal sessions validate and relay live sensor data without saving raw head
packets, QCFT archives, camera snapshots or pose-ring dumps. Startup exposure
control uses temporary images in `/run` and removes them after the calculation.
Set `XR_DIAGNOSTIC_RAW=1` explicitly for a diagnostic producer; QCFT archives stop
at 8 MiB per camera and head/controller packet archives at 32 MiB. Recording
stops when less than 2 GiB remains; live tracking continues.

Diagnostic text logs are **off by default**. Use `sudo xr-session recording --logs on`
and independently `--raw on` only for an explicit diagnostic session. Inspect with
`xr-session recording`; disable both with `sudo xr-session recording --logs off --raw off`.
Changes apply after the normal XR session restart. Operational exit results and
direct IMU cleanup counters remain available while text logs are off. When enabled, text log pipes retain first/previous/current segments of at most 256 KiB each.
`xr-retention.timer`
checks once a minute: at most eight completed run directories, seven days and
512 MiB total across the managed roots. Live processes, mounts and a two-minute
startup grace are protected; any budget held by protected runs is reported in
`/run/xr-retention-status.json`. Root-owned `/etc/xr/retention.json` can override
roots and tighten limits. Journald is capped at 128 MiB persistent / 32 MiB
volatile storage, seven days, reserving 2 GiB on the persistent filesystem.

With logs off, known SteamVR log streams drain to `/dev/null`. Unknown application
log names use a 32 MiB tmpfs fallback, discarded once per second and at session
cleanup. This preserves vendor startup/shutdown without persistent log writes.

With logs enabled, vendor streams still use the same 32 MiB tmpfs; up to 64
streams are sampled into first/previous/current files of 256 KiB each. These
diagnostic snapshots also stop below 2 GiB free space.

系统会话显式设置 `XR_SYSTEM_CONTROLS_COMMAND`、观测文件路径与 `XR_CONTROLLER_MODEL_DIR`。HyperSpace 的 Vultra 合成器不再默认查找设备路径；接口和组件锁须同时升级。

UKUI 桌面切换后的状态服务单实例退场由本仓库的桌面所有权模块处理，仅在已停止受管桌面后匹配账户、可执行文件和原会话总线。通用 HyperSpace 会话不扫描或终止宿主桌面进程。

## XROS passthrough provider

An optional profile `passthrough` object selects the private root-owned calibration
file by absolute `config` path. The camera schema remains
`org.openkylin.xr.passthrough`, version 2, with `/run/qiyu-passthrough` as the existing
producer's snapshot directory. Install `xr-runtime-passthrough` alongside HyperSpace.
The manager supplies the explicit OpenXR layer only to the scene process and starts
the producer's existing stereo export; the application has no camera implementation.

Controls start opaque and disabled for passthrough, then enable the switch only
when the current runtime session reports availability. Status is bound to the boot
and trial and expires after two seconds. `passthrough_runtime.camera` distinguishes
source freshness, distinct source frames and submitted render frames; interface
availability alone does not establish a live camera view. Losing provider status
clears passthrough/double-tap requests. Existing double-tap detection remains an
experimental session-owned action on the same preference.

MIX deployment has exercised runtime alpha/opaque switching, an independent
Vulkan2 client and normal scene shutdown with desktop restoration. Basic wearer
visibility was confirmed. The tracking producer still returns a nonzero exit on
shutdown, so the overall session validation gate remains incomplete; see the
[architecture acceptance record](https://github.com/bitsk/openkylin-xr-docs/blob/main/wiki/product-architecture.md).
Installing packages does not activate a camera profile or promote a hardware baseline.

Packaged drivers, head plugins and controller launchers follow the installed
system packages. The boot service reads the profile on each start and does not
embed their hashes. Runtime selection, configuration and diagnostic records do not require or emit
content digests, including explicitly selected experimental components.

## Stock direct IMU session

The normal A081 session uses one stock SEE direct channel at a fixed 1250 µs
period (800 Hz). The supervisor starts the SDSP plugin from `xr-device-io`,
waits for its private endpoint, then starts the existing camera/CDSP head owner.
SEE SUIDs are read from kernel sensor identity attributes; no IIO buffer is
opened and no ordinary sampling-rate setting is changed. The head consumes
the direct stream and publishes the same observed IMU history to the runtime.
There is no source or rate selection and no parallel 500/1000 Hz mode.

Listening establishes endpoint readiness only. Sensor delivery is established
by the connected head consumer; actual frequency and latency still require
measurement. Normal stop closes the head, then the SDSP producer, then the
remaining controller consumers and checks final FastRPC memory reclamation.
The installed firmware/root sensor listener remains owned by the system.
Changes are reversible through Git and rebuilding the selected source revision;
this path does not generate or retain alternative sensor packages.

## Installed OpenXR applications

The active profile supplies the system Vulkan ICD to the native scene. The
scene owner handles immersive app launch and return within the selected
runtime. The system service continues running the compositor and tracking.


## Native desktop and SteamVR application ownership

The Lumen desktop entry is `xr-session desktop --profile /etc/xr/native-desktop.json`.
Both `xr-native-desktop.v1` and `xr-direct-desktop.v1` profiles specify the graphics `user`, a private
`runtime_directory`, and `native` / `steamvr` objects. Each mode supplies an
explicit `environment` and an ordered list of system `units` that own its
hardware. A top-level `shared_units` list holds tracking for the lifetime of
the parent session, across both graphics modes. It starts before either mode
and stops after both have drained. Mode services must own graphics only. An optional `tracking_profile` points to
the existing hardware profile with isolated unit names and runtime directory;
`tracking_gain` selects its existing 16 or 64 camera preset. The parent prepares
its state and pauses the registered SDSP consumers through the existing sensor
ownership code, then restores their recorded state at final exit.
The native mode also provides ordered `children`, each with `argv`
and an optional `ready_socket`. For `xr-native-desktop.v1`, put Monado first,
then Shell, the Wayland service and scene clients. Set
`native.environment.XR_RUNTIME_JSON` explicitly for this OpenXR path.
For `xr-direct-desktop.v1`, put `xr-shell-direct` first with its desktop
socket as the readiness endpoint, followed by Wayland and the scene clients.
This process owns the display target and device connection in-process.
For a native `xr-shell` or `xr-shell-direct` child, the manager first starts
its sibling `xr-synapse-session` with the ordinary session identity. A private
descriptor handoff delivers the WM approval endpoint only to the display child.
The broker, service adapters and other clients run without the QSP1 reader
group. The broker can schedule an enrolled service when
`native.synapse_units` contains a triple of realm name, exact service unit
and enrolled peer fingerprint. A local Waydroid service uses `local` for
the fingerprint.
Both profiles use the same tracking lease, control socket and SteamVR handoff.

The hardware profile uses `scene.mode=application` for graphics-only SteamVR.
The controller prepares its existing registry/settings and starts its Gamescope
and runtime through the established launch entry. Its graphics service stops
the runtime without stopping shared tracking.

The controller creates `control.sock` in the state directory. Same-user clients
send one bounded JSON packet over SOCK_SEQPACKET. `{"op":"status"}` returns
its mode; `{"op":"launch","argv":["/usr/bin/openvr-application"]}` starts an
OpenVR application. Native clients exit in reverse dependency order. All
children are reaped and hardware services stopped before the SteamVR services
start. When the application exits, those services stop before the native
desktop is recreated. Startup, readiness and shutdown errors terminate the
transaction and preserve their failure status in the service log.

Use a separate profile and system service for qualification. Profile installation
has no activation side effects. Evidence must include physical DRM ownership,
tracking ownership and five actual application round trips on the target.

## Lumen session units

The generic `xr-lumen-session` package supplies the user settings socket,
`xr-settingsd`, the cognitive slice and its two socket-activated workers.
The graphical session can start `xr-cognitive.target` after the desktop accepts
component connections. Stopping the target closes its listeners and workers.
`xr-settingsd.socket` serves the independent settings applet. Its responses
contain observed controls and a bounded snapshot ledger from the WM.

A client sends one UTF-8 JSON line with a `prompt` string to the private
`xr-cognitive/xr-agent-dsh.sock` stream socket in the user runtime directory.
The user settings broker owns the `zhiwei` and `zhiwei_task` actions.
The former manages the provider, model, defaults and update state. The
latter starts, lists, reads and cancels local tasks. A session override
expires with the broker. Defaults live in `$XDG_CONFIG_HOME/credstore/xr-zhiwei.json`.
Each key is encrypted with `systemd-creds --user` in
`$XDG_CONFIG_HOME/credstore.encrypted` under its own name (`deepseek.key`,
`openai.key`, `anthropic.key`). The user manager loads named credentials
at worker activation. The worker passes only the selected key in the
environment of its disposable xros profile. The catalog uses fixed HTTPS
hosts. The [DeepSeek list endpoint](https://api-docs.deepseek.com/api/list-models/)
uses bearer authentication. No secret field is included in settings responses.

The local host defaults to DSH. Optional advisers need `codex` or `agy`
under `/usr/local/bin` or `/usr/bin`, user service sandbox support and a
separate login with HOME set to the corresponding
`${XDG_STATE_HOME:-$HOME/.local/state}/xr-zhiwei/{codex,antigravity}` directory.
Provision each directory with mode 0700. The operator must explicitly test
the CLI protocol and login before use. The adviser receives only approved
text and has no spatial bridge. See the [Antigravity headless protocol](https://antigravity.google/docs/cli/headless/).

For managed updates install PackageKit and `gir1.2-packagekitglib-1.0`,
configure a trusted release source for `xr-dsh-runtime`, then provision
only the intended account with
`systemctl enable --now xr-dsh-maintenance@ACCOUNT.socket`. This grants that
account metadata refresh and trusted in-series DSH upgrades. Disable the
socket to revoke access. The system worker authenticates the peer UID and
resolves the package, architecture and newer version from PackageKit.
It accepts no path, URI, command, credentials or other package name.
The user broker runs post-install DSH verification without privilege. Active workers hold a
shared lock on the installed profile directory. Installation needs the
exclusive lock and a successful post-install xros config dump. A failed
verification requires operator review of the installed version.

The `xr-agxrui-bridge.sock` worker accepts the bridge's line-oriented agent
protocol. Both workers use the same session desktop and restricted slice.

Install board-specific raw-camera and calibration path masks from
`xr-slice-profile` in the same manager as the workers. User-manager filesystem
isolation requires unprivileged user namespaces. Cross-manager CPU resource
partitioning additionally requires the system manager to delegate the CPU
controller and configure presentation affinity.

The desktop control socket reports the current display mode and its installed alternatives in its existing status response. The optional `workbench_modes` profile object maps `desktop`, `direct` and `isolated` to administrator-installed profile files. Switching requires identical session identity, runtime directory, tracking configuration and SteamVR ownership. The supervisor drains the current native children before starting the selected profile and restores the previous native children if readiness fails. Only a supervisor explicitly started with `isolated_virtual_session: true` can select the isolated mode. Such a profile must omit hardware tracking and hardware service units.

The settings broker reports available volume and backlight percentages under `levels`; `volume` and `brightness` actions return the observed hardware value after applying a change. Availability follows PipeWire and the kernel backlight provider.

The shared three-phase camera schedule takes `A081_CONTROLLER_PATTERN_SHORT_LINES`
and `A081_CONTROLLER_PATTERN_SHORT_GAIN` from the controller plan (defaults: 2 and 32).
The camera owner applies them and checks the actual QCFT controls. Explicit raw
diagnostics retain one `phaseN-reference` frame group per phase even before the
controller SDK locks. These references are marked as not submitted to the SDK;
control readback alone does not validate physical lamp/exposure alignment.

### Spatial settings management

The private settings socket accepts typed management requests. The broker
reads application IDs from GIO, device routes from PulseAudio, preferences
from the active user profile, and portal grants from the session permission
store. A separate short-lived confirmation binds the selected operation to
the target and checks it again before acting. System applications cannot
be removed. A user launcher, matching standalone AppImage in Applications,
and an installed user Flatpak have distinct removal scopes.

Desktop application handlers require desktop-file-utils. The audio entry
is only eligible when FFplay is installed. Guest windows require bubblewrap,
a session bus launcher and Pluma. Only the Wayland socket is bound into the
private guest runtime. The owner desktop and clipboard remain shared.

Update checks verify the signed xros-apt manifest against the installed
keyring and verify newer payloads by SHA-256. Whole-system installation
requires RAUC with a healthy booted root and an inactive bootable slot.
Device provisioning owns the boot health check and rollback policy.
