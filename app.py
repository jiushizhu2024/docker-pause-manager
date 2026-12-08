#!/usr/bin/env python3
"""
Docker Pause Manager - Web UI
自动 pause/unpause Docker 容器，基于 AF_PACKET 包嗅探检测流量，空闲超时 pause。
支持多端口容器、管理员登录认证、Web UI 配置管理。
"""
import json, os, time, threading, subprocess, logging, hashlib, secrets, socket as socketlib, struct, re
from functools import wraps
from flask import Flask, request, jsonify, send_file, send_from_directory, make_response

# ===== Docker SDK 兼容性修复 =====
import requests_unixsocket as _rus
import requests as _req

_unix_session = _rus.Session()
DOCKER_SOCKET = "unix://%2Fvar%2Frun%2Fdocker.sock"

def _docker_api(method, path, **kwargs):
    url = f"http+unix://%2Fvar%2Frun%2Fdocker.sock{path}"
    r = _unix_session.request(method, url, **kwargs)
    if r.status_code == 204:
        return None
    if r.status_code >= 400:
        raise Exception(f"Docker API error {r.status_code}: {r.text}")
    return r.json()

def _docker_api_stream(method, path, **kwargs):
    url = f"http+unix://%2Fvar%2Frun%2Fdocker.sock{path}"
    return _unix_session.request(method, url, stream=True, **kwargs)

# ===== Docker 容器操作封装 =====

class DockerContainer:
    def __init__(self, container_id, name, status, exit_code=None):
        self.id = container_id
        self.short_id = container_id[:12]
        self.name = name
        self.status = status
        self.exit_code = exit_code
        self._attrs = {}

    def pause(self):
        _docker_api("POST", f"/containers/{self.id}/pause")

    def unpause(self):
        _docker_api("POST", f"/containers/{self.id}/unpause")

    def start(self):
        _docker_api("POST", f"/containers/{self.id}/start")

def get_containers():
    """获取所有容器列表"""
    try:
        data = _docker_api("GET", "/containers/json?all=true")
        containers = []
        for c in data:
            containers.append({
                "id": c["Id"],
                "short_id": c["Id"][:12],
                "name": c["Names"][0].lstrip("/"),
                "status": c["State"],
                "status_raw": c["Status"],
                "image": c["Image"],
                "ports": c.get("Ports", []),
                "labels": c.get("Labels", {})
            })
        return containers
    except Exception as e:
        log.error(f"获取容器列表失败: {e}")
        return []

def get_container_ports(container_name):
    """获取容器所有端口"""
    try:
        data = _docker_api("GET", f"/containers/{container_name}/json")
        ports = []
        host_config = data.get("HostConfig", {})
        port_bindings = host_config.get("PortBindings", {}) or {}
        exposed = data.get("Config", {}).get("ExposedPorts", {}) or {}
        
        # 从 PortBindings 获取端口
        for port_proto, bindings in port_bindings.items():
            port_str, proto = port_proto.split("/")
            port = int(port_str)
            if bindings:
                for b in bindings:
                    host_port = b.get("HostPort", "")
                    if host_port:
                        ports.append({"port": int(host_port), "proto": proto})
                    else:
                        ports.append({"port": int(port), "proto": proto})
            else:
                ports.append({"port": int(port), "proto": proto})
        
        # 从 ExposedPorts 获取未绑定的端口
        for port_proto in exposed:
            port_str, proto = port_proto.split("/")
            port = int(port_str)
            if not any(p["port"] == port and p["proto"] == proto for p in ports):
                ports.append({"port": port, "proto": proto})
        
        return ports
    except Exception as e:
        log.error(f"获取容器端口失败 {container_name}: {e}")
        return []

def _iptables_rule_exists(port):
    """检查 INPUT 链是否已存在针对该端口的 DROP 规则（幂等检查）"""
    try:
        r = subprocess.run(
            ["iptables", "-C", "INPUT", "-p", "tcp", "--dport", str(port), "-j", "DROP"],
            capture_output=True, timeout=5
        )
        return r.returncode == 0
    except Exception:
        # iptables -C 不可用时（老内核等）保守返回 False，避免漏插
        return False

def _add_iptables_drop_rules(container_name):
    """为容器每个 TCP 端口添加 iptables DROP 规则，拦截 SYN 使客户端重传并触发计数。
    幂等：插入前先用 iptables -C 查重，避免重复插入导致唤醒时残留规则。"""
    try:
        ports = get_container_ports(container_name)
        for port_info in ports:
            port = port_info.get("port", 0)
            proto = port_info.get("proto", "tcp")
            if proto == "tcp" and port:
                try:
                    if _iptables_rule_exists(port):
                        log.debug(f"[{container_name}] iptables DROP 规则已存在，跳过 (port {port}/tcp)")
                        continue
                    subprocess.run(
                        ["iptables", "-I", "INPUT", "-p", "tcp", "--dport", str(port),
                         "-j", "DROP"],
                        capture_output=True, timeout=5
                    )
                    log.info(f"[{container_name}] iptables DROP 规则已添加 (port {port}/tcp)")
                except Exception as e:
                    log.warning(f"[{container_name}] iptables 规则添加失败 (port {port}): {e}")
    except Exception as e:
        log.error(f"[{container_name}] 获取端口失败: {e}")

def _remove_iptables_drop_rules(container_name):
    """移除容器所有 TCP 端口的 iptables DROP 规则（循环删除直到不存在，清掉历史重复），并清除计数跟踪"""
    global _iptables_drop_counts
    try:
        ports = get_container_ports(container_name)
        for port_info in ports:
            port = port_info.get("port", 0)
            proto = port_info.get("proto", "tcp")
            if proto == "tcp" and port:
                try:
                    # 循环删除，清掉可能存在的历史重复规则，保证端口彻底开放
                    removed = 0
                    while _iptables_rule_exists(port):
                        subprocess.run(
                            ["iptables", "-D", "INPUT", "-p", "tcp", "--dport", str(port),
                             "-j", "DROP"],
                            capture_output=True, timeout=5
                        )
                        removed += 1
                    if removed:
                        log.info(f"[{container_name}] iptables DROP 规则已移除 (port {port}/tcp, 共{removed}条)")
                    _iptables_drop_counts.pop(f"{container_name}:{port}", None)
                except Exception:
                    pass
    except Exception as e:
        log.error(f"[{container_name}] 获取端口失败: {e}")

def pause_container(container_name):
    container = get_container(container_name)
    if container and container.status == "running":
        try:
            container.pause()
            log.info(f"[{container_name}] 已暂停 (pause)")
            # 暂停后同样加 iptables DROP 规则，走可靠的计数器唤醒路径（与 stop 模式一致）
            _add_iptables_drop_rules(container_name)
            return True
        except Exception as e:
            log.error(f"[{container_name}] 暂停失败: {e}")
            return False
    return False

def unpause_container(container_name):
    container = get_container(container_name)
    if container and container.status == "paused":
        try:
            container.unpause()
            log.info(f"[{container_name}] 已唤醒 (unpause)")
            # 唤醒后移除 iptables DROP 规则，恢复端口可达
            _remove_iptables_drop_rules(container_name)
            return True
        except Exception as e:
            log.error(f"[{container_name}] 唤醒失败: {e}")
            return False
    return False

def stop_container(container_name):
    """停止容器并添加 iptables DROP 规则拦截 SYN，使客户端 TCP 重传"""
    container = get_container(container_name)
    if not container or container.status != "running":
        return False
    try:
        # 停止容器
        _docker_api("POST", f"/containers/{container.id}/stop")
        # 为每个 TCP 端口添加 iptables DROP 规则（幂等）
        _add_iptables_drop_rules(container_name)
        log.info(f"[{container_name}] 已停止 (stop)")
        return True
    except Exception as e:
        log.error(f"[{container_name}] 停止失败: {e}")
        return False

def start_container(container_name):
    """启动容器并移除 iptables DROP 规则"""
    container = get_container(container_name)
    if not container:
        # 宿主机重启后 dockerd 需要时间 restore 容器，期间 API 可能失败/404
        log.error(f"[{container_name}] 获取容器信息失败（Docker daemon 未就绪或容器不存在）")
        return False
    try:
        if container.status == "exited":
            _docker_api("POST", f"/containers/{container.id}/start")
            log.info(f"[{container_name}] 已启动 (start)")
        # 移除 iptables DROP 规则（幂等，清掉历史重复，保证端口彻底开放）
        _remove_iptables_drop_rules(container_name)
        return True
    except Exception as e:
        log.error(f"[{container_name}] 启动失败: {e}")
        return False

def get_container(container_name):
    try:
        data = _docker_api("GET", f"/containers/{container_name}/json")
        return DockerContainer(
            data["Id"],
            data["Name"].lstrip("/"),
            data["State"]["Status"],
            data["State"].get("ExitCode")
        )
    except Exception:
        return None

def get_container_bridge(container_name):
    """获取容器所属的宿主机网桥接口名（br-<NetworkID前12位>）。
    每个 Docker compose 网络对应一个独立 br- 网桥，容器流量只经过其所属网桥。
    返回 None 表示无法确定（容器未运行、host 网络等），调用方应跳过该容器的网桥监听。
    """
    try:
        data = _docker_api("GET", f"/containers/{container_name}/json")
        networks = data.get("NetworkSettings", {}).get("Networks", {}) or {}
        for _net_name, net_info in networks.items():
            nid = net_info.get("NetworkID", "")
            if nid:
                return f"br-{nid[:12]}"
    except Exception:
        pass
    return None

def get_container_state(container_name):
    container = get_container(container_name)
    if not container:
        return {"status": "not_found", "name": container_name}
    return {
        "name": container.name,
        "status": container.status,
        "id": container.id
    }

# ===== 配置文件管理 =====

CONFIG_PATH = os.environ.get("CONFIG_PATH", "/app/config.json")
STATE_PATH = os.environ.get("STATE_PATH", "/app/state.json")

# 密码哈希函数
def hash_password(pw):
    return hashlib.sha256(pw.encode()).hexdigest()

DEFAULT_PASSWORD = "admin123"
DEFAULT_PASSWORD_HASH = hash_password(DEFAULT_PASSWORD)

# 默认配置
DEFAULT_CONFIG = {
    "admin_password": DEFAULT_PASSWORD_HASH,
    "idle_timeout": 300,
    "check_interval": 10,
    "net_interface": "eth0",
    "theme": "light",
    "language": "zh-CN",
    "containers": {}
}

LISTEN_HOST = os.environ.get("LISTEN_HOST", "IP#19e362")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "5287"))
APP_VERSION = "1.5.4"
JWT_SECRET = secrets.token_hex(32)
JWT_ALGORITHM = "HS256"
JWT_EXP_HOURS = 24

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("pause-manager")

def ensure_config_file(path, default_content):
    if not os.path.exists(path):
        log.info(f"[startup] {path} 不存在，正在创建默认配置...")
        dir_name = os.path.dirname(path)
        if dir_name:
            os.makedirs(dir_name, exist_ok=True)
        with open(path, "w") as f:
            json.dump(default_content, f, ensure_ascii=False, indent=2)
        log.info(f"[startup] {path} 默认配置已创建")

ensure_config_file(CONFIG_PATH, DEFAULT_CONFIG)
ensure_config_file(STATE_PATH, {})

app = Flask(__name__, static_folder=None)

def load_config():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_config(cfg):
    dir_name = os.path.dirname(CONFIG_PATH)
    if dir_name:
        os.makedirs(dir_name, exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

CONFIG = load_config()

# 管理员密码（从配置文件加载哈希值）
_stored_hash = CONFIG.get("admin_password")
ADMIN_PASSWORD_HASH = _stored_hash if _stored_hash else DEFAULT_PASSWORD_HASH

# 连续空闲超时（秒），默认 5 分钟
DEFAULT_IDLE_TIMEOUT = CONFIG.get("idle_timeout", 300)

# 轮询间隔（秒）
CHECK_INTERVAL = CONFIG.get("check_interval", 10)

# 监控的容器列表
MONITORED_CONTAINERS = CONFIG.get("containers", {})
NETWORK_INTERFACE = CONFIG.get("net_interface", "eth0")

# ========== AF_PACKET 包嗅探 ==========\

class EventQueue:
    """事件队列：存储需要唤醒的端口事件"""
    def __init__(self):
        self.events = {}  # port -> set of container names
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
    
    def add(self, port, container_name):
        """添加唤醒事件"""
        with self.condition:
            if port not in self.events:
                self.events[port] = set()
            self.events[port].add(container_name)
            self.condition.notify_all()
    
    def get_all(self):
        """获取所有事件并清空队列"""
        with self.condition:
            if not self.events:
                return {}
            result = {port: set(names) for port, names in self.events.items()}
            self.events.clear()
            return result

event_queue = EventQueue()

class PacketCounter:
    ETHERTYPE_IP = 0x0800
    PROTO_TCP = 6
    PROTO_TCP_SYN = 0x02  # TCP SYN flag for connection initiation
    PROTO_UDP = 17
    
    def __init__(self, interface, ports):
        self.interface = interface
        self.ports = set(ports)
        # br_iface -> set(container_names)：该网桥上被监控的容器
        self.container_bridges = {}
        self.packet_counts = {}
        self.lock = threading.Lock()
        self.running = False
        self.thread = None
        self.sock = None
        self.interfaces = []

    def set_container_bridges(self, container_bridges):
        """设置 网桥接口 -> 容器名 的映射，仅监听被监控容器所属的网桥。
        每个网桥通常只承载一个容器，流量天然隔离，避免同端口其它容器的流量误判。"""
        self.container_bridges = container_bridges
        # 收集需要监听的网桥接口
        self.interfaces = list(dict.fromkeys(container_bridges.keys()))

    def start(self):
        if self.running:
            return
        if not self.interfaces:
            self.interfaces = self._discover_interfaces()
        log.info(f"[AF_PACKET] 接口列表: {self.interfaces}")
        
        self.running = True
        self.sock = None
        self.thread = threading.Thread(target=self._rx_loop, daemon=True)
        self.thread.start()
        time.sleep(1)
        if self.thread.is_alive():
            log.info(f"[AF_PACKET] 启动包嗅探，监听 {self.interfaces}，端口 {sorted(self.ports)}")
        else:
            log.error("[AF_PACKET] 启动失败")

    def _discover_interfaces(self):
        # 兜底：若未通过 set_container_bridges 设置，回退到监听所有 br- 网桥 + 主接口
        interfaces = []
        try:
            interfaces.append(self.interface)
            try:
                import subprocess
                result = subprocess.run(["ip", "link", "show"], capture_output=True, text=True, timeout=5)
                for line in result.stdout.split("\n"):
                    if line.strip().startswith("br-") and ": <" in line:
                        iface = line.split(":")[0].strip()
                        interfaces.append(iface)
            except (FileNotFoundError, subprocess.TimeoutExpired):
                try:
                    with open("/proc/net/dev", "r") as f:
                        for line in f:
                            if line.strip().startswith("br-"):
                                iface = line.split(":")[0].strip()
                                interfaces.append(iface)
                except:
                    pass
        except Exception as e:
            log.debug(f"发现接口失败: {e}")
        return list(set(interfaces))
    
    def stop(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except:
                pass
        if self.thread:
            self.thread.join(timeout=2)
        log.info("[AF_PACKET] 包嗅探已停止")
    
    def _rx_loop(self):
        import threading
        
        def _listen_iface(iface):
            # bind 失败时重试而非直接放弃：宿主机重启后 Docker 网桥可能晚于
            # DPM 启动才创建（如 br-f157957f60e3 No such device），一次性失败
            # 会导致该网桥上的容器永久无法通过 AF_PACKET 唤醒。每 10s 重试直到成功或退出。
            while self.running:
                sock = None
                try:
                    sock = socketlib.socket(socketlib.AF_PACKET, socketlib.SOCK_RAW, socketlib.htons(self.ETHERTYPE_IP))
                    sock.bind((iface, self.ETHERTYPE_IP))
                    sock.settimeout(1.0)
                    log.info(f"[AF_PACKET] 监听接口 {iface}")
                    while self.running:
                        try:
                            data = sock.recv(2048)
                            self._parse_packet(data, iface)
                        except socketlib.timeout:
                            continue
                        except Exception as e:
                            if self.running:
                                log.debug(f"[AF_PACKET] {iface}: {e}")
                    break  # running=False 时正常退出
                except Exception as e:
                    if not self.running:
                        break
                    log.warning(f"[AF_PACKET] 启动 {iface} 失败: {e}，10s 后重试")
                    time.sleep(10)
                finally:
                    if sock:
                        try:
                            sock.close()
                        except:
                            pass
        
        threads = []
        for iface in self.interfaces:
            t = threading.Thread(target=_listen_iface, args=(iface,), daemon=True)
            t.start()
            threads.append(t)
        
        while self.running:
            time.sleep(1)
    
    def _parse_packet(self, data, iface=None):
        if len(data) < 34:
            return
        eth_type = struct.unpack('!H', data[12:14])[0]
        if eth_type != self.ETHERTYPE_IP:
            return
        
        ip_header = data[14:]
        if len(ip_header) < 20:
            return
        
        proto = ip_header[9]
        
        if proto == self.PROTO_TCP:
            if len(ip_header) < 32:
                return
            src_port = struct.unpack('!H', ip_header[20:22])[0]
            dst_port = struct.unpack('!H', ip_header[22:24])[0]
            self._count_port(src_port, iface)
            self._count_port(dst_port, iface)
        
        elif proto == self.PROTO_UDP:
            if len(ip_header) < 28:
                return
            src_port = struct.unpack('!H', ip_header[20:22])[0]
            dst_port = struct.unpack('!H', ip_header[22:24])[0]
            self._count_port(src_port, iface)
            self._count_port(dst_port, iface)
    
    def _count_port(self, port, iface=None):
        if port not in self.ports:
            return
        # 通过监听的网桥接口确定所属容器（每个网桥只承载被监控的容器）
        containers = self.container_bridges.get(iface, set())
        with self.lock:
            self.packet_counts[port] = self.packet_counts.get(port, 0) + 1
        if containers:
            for cname in containers:
                event_queue.add(port, cname)
        else:
            # 兜底：未匹配到网桥（如默认网桥回退监听）时按任意容器处理
            event_queue.add(port, None)
    
    def get_count(self, port):
        with self.lock:
            return self.packet_counts.get(port, 0)
    
    def reset_count(self, port):
        with self.lock:
            self.packet_counts[port] = 0

packet_counter = None

def init_packet_counter():
    global packet_counter
    if packet_counter:
        packet_counter.stop()
    
    all_ports = set()
    for cfg in MONITORED_CONTAINERS.values():
        for port_info in cfg.get("ports", []):
            all_ports.add(int(port_info.get("port", 0)))
    
    if not all_ports:
        return
    
    packet_counter = PacketCounter(NETWORK_INTERFACE, all_ports)
    
    # 构建 网桥接口 -> 被监控容器 的映射，仅监听被监控容器所属的网桥
    # 每个 compose 网络对应一个独立 br- 网桥，只承载该容器流量，天然隔离，
    # 避免其它容器（如 headscale 在 docker0）的同端口流量被误判为被监控容器被访问。
    container_bridges = {}
    for name in MONITORED_CONTAINERS:
        br = get_container_bridge(name)
        if br:
            container_bridges.setdefault(br, set()).add(name)
            log.info(f"[AF_PACKET] 容器 {name} -> 监听网桥 {br}")
        else:
            log.warning(f"[AF_PACKET] 容器 {name} 无法确定网桥，将依赖 iptables DROP 规则唤醒")
    packet_counter.set_container_bridges(container_bridges)
    packet_counter.start()


# ========== 登录认证 ==========

def verify_token(token):
    return token == hashlib.sha256(f"dpm-{ADMIN_PASSWORD_HASH}".encode()).hexdigest()

def token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.args.get("token")
        if not token or not verify_token(token):
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated

@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json()
    if not data or hash_password(data.get("password", "")) != ADMIN_PASSWORD_HASH:
        return jsonify({"error": "密码错误"}), 401
    token = hashlib.sha256(f"dpm-{ADMIN_PASSWORD_HASH}".encode()).hexdigest()
    return jsonify({"success": True, "token": token})

@app.route("/api/status")
@token_required
def api_status():
    result = {"containers": [], "paused": 0, "running": 0, "total": 0}
    for name, state in monitor.container_states.items():
        container = get_container_state(name)
        entry = {
            "name": name,
            "status": container["status"],
            "idle_seconds": state["idle_seconds"],
            "idle_timeout": state["idle_timeout"],
            "is_paused_by_us": state["is_paused_by_us"],
            "ports": state["ports"],
            "sleep_mode": state.get("sleep_mode", "pause")
        }
        result["containers"].append(entry)
        result["total"] += 1
        if state["is_paused_by_us"]:
            result["paused"] += 1
        else:
            result["running"] += 1
    return jsonify(result)

@app.route("/api/pause/<container_name>", methods=["POST"])
@token_required
def api_pause(container_name):
    if pause_container(container_name):
        if container_name in monitor.container_states:
            monitor.container_states[container_name]["is_paused_by_us"] = True
        return jsonify({"success": True})
    return jsonify({"success": False, "error": "容器不存在或未运行"}), 404

@app.route("/api/stop/<container_name>", methods=["POST"])
@token_required
def api_stop(container_name):
    """手动停止容器（stop 模式）"""
    if stop_container(container_name):
        if container_name in monitor.container_states:
            monitor.container_states[container_name]["is_paused_by_us"] = True
        return jsonify({"success": True})
    return jsonify({"success": False, "error": "容器不存在或未运行"}), 404

@app.route("/api/unpause/<container_name>", methods=["POST"])
@token_required
def api_unpause(container_name):
    # 根据容器当前状态选择唤醒方式
    container = get_container(container_name)
    if not container:
        return jsonify({"success": False, "error": "容器不存在"}), 404
    
    if container.status == "paused":
        unpause_container(container_name)
    elif container.status == "exited":
        start_container(container_name)
    else:
        return jsonify({"success": False, "error": "容器未暂停或未停止"}), 404
    
    if container_name in monitor.container_states:
        monitor.container_states[container_name]["is_paused_by_us"] = False
        monitor.container_states[container_name]["idle_seconds"] = 0
    return jsonify({"success": True})

@app.route("/api/start/<container_name>", methods=["POST"])
@token_required
def api_start(container_name):
    if start_container(container_name):
        if container_name in monitor.container_states:
            monitor.container_states[container_name]["is_paused_by_us"] = False
            monitor.container_states[container_name]["idle_seconds"] = 0
        return jsonify({"success": True})
    return jsonify({"success": False, "error": "容器不存在或未退出"}), 404

@app.route("/api/containers")
@token_required
def api_list_containers():
    """获取所有 Docker 容器"""
    containers = get_containers()
    # 过滤掉已监控的容器，并添加监控状态
    result = []
    for c in containers:
        is_monitored = c["name"] in MONITORED_CONTAINERS
        # 使用 get_container_ports 获取标准化的端口列表
        ports = get_container_ports(c["name"])
        result.append({
            "name": c["name"],
            "status": c["status"],
            "ports": ports,
            "monitored": is_monitored,
            "sleep_mode": MONITORED_CONTAINERS.get(c["name"], {}).get("sleep_mode", "pause") if is_monitored else "pause"
        })
    return jsonify(result)

@app.route("/api/ports/<container_name>")
@token_required
def api_container_ports(container_name):
    """获取容器的所有端口"""
    ports = get_container_ports(container_name)
    return jsonify(ports)

@app.route("/api/add_container", methods=["POST"])
@token_required
def api_add_container():
    """添加容器到监控"""
    data = request.get_json()
    if not data:
        return jsonify({"error": "无效请求"}), 400
    
    container_name = data.get("name")
    ports = data.get("ports", [])
    idle_timeout = data.get("idle_timeout", DEFAULT_IDLE_TIMEOUT)
    
    if not container_name or not ports:
        return jsonify({"error": "容器名和端口不能为空"}), 400
    
    # 检查容器是否存在
    container = get_container(container_name)
    if not container:
        return jsonify({"error": f"容器 {container_name} 不存在"}), 404
    
    # 如果容器已暂停或停止，先唤醒再添加
    if container.status == "paused":
        unpause_container(container_name)
        log.info(f"[{container_name}] 添加前已唤醒 (was paused)")
    elif container.status == "exited":
        start_container(container_name)
        log.info(f"[{container_name}] 添加前已启动 (was stopped)")

    # 添加或更新配置
    cfg_entry = {
        "ports": ports,
        "idle_timeout": int(idle_timeout) if idle_timeout else DEFAULT_IDLE_TIMEOUT,
        "sleep_mode": data.get("sleep_mode", "pause")
    }
    
    MONITORED_CONTAINERS[container_name] = cfg_entry
    save_config({"admin_password": ADMIN_PASSWORD_HASH, "idle_timeout": DEFAULT_IDLE_TIMEOUT,
                 "check_interval": CHECK_INTERVAL, "net_interface": NETWORK_INTERFACE,
                 "theme": CONFIG.get("theme", "light"), "language": CONFIG.get("language", "zh-CN"),
                 "containers": MONITORED_CONTAINERS})
    
    # 更新监控器
    monitor.update_config(MONITORED_CONTAINERS)
    
    # 重新初始化包计数器
    init_packet_counter()
    
    log.info(f"[{container_name}] 已添加到监控，端口: {ports}")
    return jsonify({"success": True, "message": f"已添加 {container_name}"})

@app.route("/api/remove_container", methods=["POST"])
@token_required
def api_remove_container():
    """从监控中移除容器，先唤醒再删除"""
    data = request.get_json()
    container_name = data.get("name")

    if not container_name:
        return jsonify({"error": "容器名不能为空"}), 400

    # 先唤醒容器（无论当前状态）
    container = get_container(container_name)
    if container:
        if container.status == "paused":
            unpause_container(container_name)
            log.info(f"[{container_name}] 删除前已唤醒")
        elif container.status == "exited":
            start_container(container_name)
            log.info(f"[{container_name}] 删除前已启动")

    # 从监控配置中删除
    if container_name in MONITORED_CONTAINERS:
        del MONITORED_CONTAINERS[container_name]
    if container_name in monitor.container_states:
        del monitor.container_states[container_name]

    # 保存配置
    save_config({"admin_password": ADMIN_PASSWORD_HASH, "idle_timeout": DEFAULT_IDLE_TIMEOUT,
                 "check_interval": CHECK_INTERVAL, "net_interface": NETWORK_INTERFACE,
                 "theme": CONFIG.get("theme", "light"), "language": CONFIG.get("language", "zh-CN"),
                 "containers": MONITORED_CONTAINERS})
    init_packet_counter()
    log.info(f"[{container_name}] 已从监控中移除")

    return jsonify({"success": True})


@app.route("/api/remove_containers_batch", methods=["POST"])
@token_required
def api_remove_containers_batch():
    """批量移除容器"""
    data = request.get_json()
    names = data.get("names", [])
    if not names:
        return jsonify({"error": "容器名列表不能为空"}), 400

    for container_name in names:
        container = get_container(container_name)
        if container:
            if container.status == "paused":
                unpause_container(container_name)
            elif container.status == "exited":
                start_container(container_name)
        if container_name in MONITORED_CONTAINERS:
            del MONITORED_CONTAINERS[container_name]
        if container_name in monitor.container_states:
            del monitor.container_states[container_name]

    save_config({"admin_password": ADMIN_PASSWORD_HASH, "idle_timeout": DEFAULT_IDLE_TIMEOUT,
                 "check_interval": CHECK_INTERVAL, "net_interface": NETWORK_INTERFACE,
                 "theme": CONFIG.get("theme", "light"), "language": CONFIG.get("language", "zh-CN"),
                 "containers": MONITORED_CONTAINERS})
    init_packet_counter()
    log.info(f"已批量移除 {len(names)} 个容器: {names}")
    return jsonify({"success": True, "count": len(names)})


@app.route("/api/edit_container", methods=["POST"])
@token_required
def api_edit_container():
    """编辑容器配置（端口和空闲超时）"""
    data = request.get_json()
    container_name = data.get("name")
    ports = data.get("ports", [])
    idle_timeout = data.get("idle_timeout")

    if not container_name:
        return jsonify({"error": "容器名不能为空"}), 400
    if not ports:
        return jsonify({"error": "端口不能为空"}), 400

    # 检查容器是否存在
    container = get_container(container_name)
    if not container:
        return jsonify({"error": f"容器 {container_name} 不存在"}), 404

    # 如果容器已暂停或停止，先唤醒再修改配置（避免睡眠模式切换后无法唤醒）
    if container.status == "paused":
        unpause_container(container_name)
        log.info(f"[{container_name}] 编辑前已唤醒 (was paused)")
        if container_name in monitor.container_states:
            monitor.container_states[container_name]["is_paused_by_us"] = False
            monitor.container_states[container_name]["idle_seconds"] = 0
    elif container.status == "exited":
        start_container(container_name)
        log.info(f"[{container_name}] 编辑前已启动 (was stopped)")
        if container_name in monitor.container_states:
            monitor.container_states[container_name]["is_paused_by_us"] = False
            monitor.container_states[container_name]["idle_seconds"] = 0

    # 更新配置
    MONITORED_CONTAINERS[container_name] = {
        "ports": ports,
        "idle_timeout": int(idle_timeout) if idle_timeout else DEFAULT_IDLE_TIMEOUT,
        "sleep_mode": data.get("sleep_mode", "pause")
    }

    # 更新监控器状态
    if container_name in monitor.container_states:
        monitor.container_states[container_name]["ports"] = ports
        if idle_timeout:
            monitor.container_states[container_name]["idle_timeout"] = int(idle_timeout)
        monitor.container_states[container_name]["sleep_mode"] = data.get("sleep_mode", "pause")

    # 保存配置
    save_config({"admin_password": ADMIN_PASSWORD_HASH, "idle_timeout": DEFAULT_IDLE_TIMEOUT,
                 "check_interval": CHECK_INTERVAL, "net_interface": NETWORK_INTERFACE,
                 "theme": CONFIG.get("theme", "light"), "language": CONFIG.get("language", "zh-CN"),
                 "containers": MONITORED_CONTAINERS})

    # 重新初始化包计数器
    init_packet_counter()
    log.info(f"[{container_name}] 配置已更新，端口: {ports}, 空闲超时: {idle_timeout or DEFAULT_IDLE_TIMEOUT}s")

    return jsonify({"success": True, "message": f"已更新 {container_name}"})

@app.route("/api/settings", methods=["GET", "PUT"])
def api_settings():
    """获取或更新全局设置"""
    global ADMIN_PASSWORD_HASH, DEFAULT_IDLE_TIMEOUT, CHECK_INTERVAL, NETWORK_INTERFACE
    
    if request.method == "GET":
        return jsonify({
            "version": APP_VERSION,
            "idle_timeout": DEFAULT_IDLE_TIMEOUT,
            "check_interval": CHECK_INTERVAL,
            "net_interface": NETWORK_INTERFACE,
            "theme": CONFIG.get("theme", "light"),
            "language": CONFIG.get("language", "zh-CN")
        })
    
    # PUT - 更新设置
    data = request.get_json()
    if not data:
        return jsonify({"error": "无效请求"}), 400
    
    # 验证 token
    token = request.args.get("token")
    if not token or not verify_token(token):
        return jsonify({"error": "Unauthorized"}), 401
    
    # 处理密码修改
    if "password_update" in data and data["password_update"]:
        pw_update = data["password_update"]
        old_pw = pw_update.get("old_password", "")
        new_pw = pw_update.get("new_password", "")
        if hash_password(old_pw) != ADMIN_PASSWORD_HASH:
            return jsonify({"error": "当前密码错误"}), 401
        if len(new_pw) < 4:
            return jsonify({"error": "密码至少4位"}), 400
        new_hash = hash_password(new_pw)
        ADMIN_PASSWORD_HASH = new_hash
        CONFIG["admin_password"] = new_hash
    
    if "idle_timeout" in data:
        DEFAULT_IDLE_TIMEOUT = int(data["idle_timeout"])
    if "check_interval" in data:
        CHECK_INTERVAL = int(data["check_interval"])
    if "net_interface" in data:
        NETWORK_INTERFACE = data["net_interface"]
    if "theme" in data:
        CONFIG["theme"] = data["theme"]
    if "language" in data:
        CONFIG["language"] = data["language"]
    
    save_config({**CONFIG, "idle_timeout": DEFAULT_IDLE_TIMEOUT, "check_interval": CHECK_INTERVAL,
                 "net_interface": NETWORK_INTERFACE, "containers": MONITORED_CONTAINERS})
    
    log.info(f"设置已更新: theme={CONFIG.get('theme')}, language={CONFIG.get('language')}")
    return jsonify({"success": True})

@app.route("/api/config", methods=["GET", "POST"])
@token_required
def api_config():
    if request.method == "GET":
        return jsonify(MONITORED_CONTAINERS)
    
    data = request.get_json()
    if not data:
        return jsonify({"error": "无效请求"}), 400
    
    MONITORED_CONTAINERS.clear()
    for name, cfg in data.items():
        MONITORED_CONTAINERS[name] = cfg
    
    monitor.update_config(MONITORED_CONTAINERS)
    save_config({"admin_password": ADMIN_PASSWORD_HASH, "idle_timeout": DEFAULT_IDLE_TIMEOUT,
                 "check_interval": CHECK_INTERVAL, "net_interface": NETWORK_INTERFACE,
                 "theme": CONFIG.get("theme", "light"), "language": CONFIG.get("language", "zh-CN"),
                 "containers": MONITORED_CONTAINERS})
    init_packet_counter()
    
    return jsonify({"success": True})

@app.route("/api/i18n/<lang>")
@token_required
def api_i18n(lang):
    i18n = {
        "zh-CN": {
            "title": "Docker Pause Manager",
            "pause": "暂停",
            "unpause": "唤醒",
            "start": "启动",
            "settings": "全局设置",
            "containers": "监控容器",
            "add_container": "添加容器",
            "remove": "移除",
            "edit": "编辑",
            "idle_timeout": "空闲超时",
            "seconds": "秒",
            "global_idle_timeout": "全局空闲超时",
            "theme": "主题",
            "language": "语言",
            "light": "亮色",
            "dark": "暗色",
            "refresh": "刷新",
            "status": "状态",
            "running": "运行中",
            "paused": "已暂停",
            "idle_time": "空闲时间",
            "ports": "端口",
            "select_all": "全选",
            "selected": "已选",
            "auto_add_ports": "自动添加端口",
            "custom_ports": "手动添加端口",
            "port": "端口",
            "proto": "协议",
            "tcp": "TCP",
            "udp": "UDP",
            "add_port": "添加端口",
            "per_container_timeout": "单独超时设置",
            "use_global": "使用全局",
            "save": "保存",
            "cancel": "取消",
            "confirm": "确认",
            "edit_container": "编辑容器",
            "select_container": "请选择容器",
            "add_ports": "请添加端口",
            "added": "已添加",
            "saved": "已保存",
            "no_containers": "暂无监控容器，点击\"添加容器\"开始",
            "remove_confirm": "确认移除",
            "password": "请输入密码",
            "stop": "停止",
            "sleep_mode": "睡眠模式",
            "mode_pause": "暂停(保留内存)",
            "mode_stop": "停止(释放全部)",
            "stopped": "已停止",
            "batch_hint": "按住 Ctrl 点击可多选",
            "remove_selected": "删除选中",
            "no_ports": "无端口",
            "removed": "已移除"
        },
        "zh-TW": {
            "title": "Docker Pause Manager",
            "pause": "暫停",
            "unpause": "喚醒",
            "start": "啟動",
            "settings": "全域設定",
            "containers": "監控容器",
            "add_container": "新增容器",
            "remove": "移除",
            "edit": "編輯",
            "idle_timeout": "閒置超時",
            "seconds": "秒",
            "global_idle_timeout": "全域閒置超時",
            "theme": "主題",
            "language": "語言",
            "light": "亮色",
            "dark": "暗色",
            "refresh": "重新整理",
            "status": "狀態",
            "running": "執行中",
            "paused": "已暫停",
            "idle_time": "閒置時間",
            "ports": "埠",
            "select_all": "全選",
            "selected": "已選",
            "auto_add_ports": "自動新增埠",
            "custom_ports": "手動新增埠",
            "port": "埠",
            "proto": "協定",
            "tcp": "TCP",
            "udp": "UDP",
            "add_port": "新增埠",
            "per_container_timeout": "個別超時設定",
            "use_global": "使用全域",
            "save": "儲存",
            "cancel": "取消",
            "confirm": "確認",
            "edit_container": "編輯容器",
            "select_container": "請選擇容器",
            "add_ports": "請新增埠",
            "added": "已新增",
            "saved": "已儲存",
            "no_containers": "暫無監控容器，點擊\"新增容器\"開始",
            "remove_confirm": "確認移除",
            "password": "請輸入密碼",
            "stop": "停止",
            "sleep_mode": "睡眠模式",
            "mode_pause": "暫停(保留記憶體)",
            "mode_stop": "停止(釋放全部)",
            "stopped": "已停止",
            "batch_hint": "按住 Ctrl 點擊可多選",
            "remove_selected": "刪除選中",
            "no_ports": "無埠",
            "removed": "已移除"
        },
        "en": {
            "title": "Docker Pause Manager",
            "pause": "Pause",
            "unpause": "Unpause",
            "start": "Start",
            "settings": "Settings",
            "containers": "Containers",
            "add_container": "Add Container",
            "remove": "Remove",
            "edit": "Edit",
            "idle_timeout": "Idle Timeout",
            "seconds": "seconds",
            "global_idle_timeout": "Global Idle Timeout",
            "theme": "Theme",
            "language": "Language",
            "light": "Light",
            "dark": "Dark",
            "refresh": "Refresh",
            "status": "Status",
            "running": "Running",
            "paused": "Paused",
            "idle_time": "Idle Time",
            "ports": "Ports",
            "select_all": "Select All",
            "selected": "selected",
            "auto_add_ports": "Auto Add Ports",
            "custom_ports": "Custom Ports",
            "port": "Port",
            "proto": "Proto",
            "tcp": "TCP",
            "udp": "UDP",
            "add_port": "Add Port",
            "per_container_timeout": "Per-Container Timeout",
            "use_global": "Use Global",
            "save": "Save",
            "cancel": "Cancel",
            "confirm": "Confirm",
            "edit_container": "Edit Container",
            "select_container": "Please select a container",
            "add_ports": "Please add ports",
            "added": "Added",
            "saved": "Saved",
            "no_containers": "No containers being monitored, click 'Add Container' to start",
            "remove_confirm": "Confirm removal",
            "password": "Enter password",
            "stop": "Stop",
            "sleep_mode": "Sleep Mode",
            "mode_pause": "Pause (keep memory)",
            "mode_stop": "Stop (release all)",
            "stopped": "Stopped",
            "batch_hint": "Hold Ctrl to select multiple",
            "remove_selected": "Remove Selected",
            "no_ports": "No ports",
            "removed": "Removed"
        }
    }
    return jsonify(i18n.get(lang, i18n["en"]))

# ========== 容器监控循环 ==========

class ContainerMonitor:
    def __init__(self):
        self.container_states = {}
        self.lock = threading.Lock()
        self.running = True
        self._load_state()

    def _save_state(self):
        try:
            # 保留已有 _meta（如 last_boot 重启标记），避免每次保存被覆盖
            meta = {}
            try:
                if os.path.exists(STATE_PATH):
                    with open(STATE_PATH, "r") as f:
                        prev = json.load(f)
                    if isinstance(prev, dict) and isinstance(prev.get("_meta"), dict):
                        meta = prev["_meta"]
            except Exception:
                pass
            state = {"_meta": meta}
            for name, s in self.container_states.items():
                state[name] = {
                    "is_paused_by_us": s.get("is_paused_by_us", False),
                    "restored_from_reboot": s.get("restored_from_reboot", False),
                }
            state_dir = os.path.dirname(STATE_PATH)
            if state_dir:
                os.makedirs(state_dir, exist_ok=True)
            with open(STATE_PATH, "w") as f:
                json.dump(state, f)
        except Exception as e:
            log.warning(f"保存状态失败: {e}")

    def _load_state(self):
        try:
            if os.path.exists(STATE_PATH):
                with open(STATE_PATH, "r") as f:
                    return json.load(f)
        except Exception as e:
            log.warning(f"加载状态失败: {e}")
        return {}

    def update_config(self, containers_cfg):
        with self.lock:
            saved_state = self._load_state()
            for name, cfg in containers_cfg.items():
                prev = saved_state.get(name, {})
                was_paused_by_us = prev.get("is_paused_by_us", False)
                if name not in self.container_states:
                    self.container_states[name] = {
                        "idle_seconds": 0,
                        "is_paused_by_us": was_paused_by_us,
                        "ports": cfg.get("ports", []),
                        "idle_timeout": cfg.get("idle_timeout", DEFAULT_IDLE_TIMEOUT),
                        "sleep_mode": cfg.get("sleep_mode", "pause"),
                    }
                else:
                    # 更新已有容器的配置
                    self.container_states[name]["ports"] = cfg.get("ports", [])
                    self.container_states[name]["idle_timeout"] = cfg.get("idle_timeout", DEFAULT_IDLE_TIMEOUT)
                    self.container_states[name]["sleep_mode"] = cfg.get("sleep_mode", "pause")
            for name in list(self.container_states.keys()):
                if name not in containers_cfg:
                    del self.container_states[name]

    def run_check(self):
        with self.lock:
            needs_save = False
            for name, state in self.container_states.items():
                ports = state["ports"]
                idle_timeout = state["idle_timeout"]
                sleep_mode = state.get("sleep_mode", "pause")

                container = get_container(name)
                if not container:
                    continue

                # --- exited 状态处理（stop 模式、重启恢复、或容器自行崩溃退出） ---
                if container.status == "exited":
                    # 若容器非由 DPM 停掉（自行崩溃 / 外部手动 stop）：DPM 接管，
                    # 挂上 iptables DROP 唤醒钩子，保证网络访问也能唤醒。
                    if not state["is_paused_by_us"]:
                        log.info(f"[{name}] 容器已退出(exit_code={container.exit_code})，DPM 接管并挂 DROP 唤醒规则")
                        _add_iptables_drop_rules(name)
                        state["is_paused_by_us"] = True
                        state["idle_seconds"] = 0
                        needs_save = True
                    # DPM 托管休眠的容器：检测到流量后启动
                    if has_new_connection(name, ports):
                        log.info(f"[{name}] 检测到流量，正在启动 (stop mode)")
                        start_container(name)
                        state["idle_seconds"] = 0
                        state["is_paused_by_us"] = False
                        needs_save = True
                    continue

                # --- paused 状态处理 ---
                if container.status == "paused" and not state["is_paused_by_us"]:
                    # 非 DPM 暂停的容器（外部 docker pause）：接管并挂 DROP 唤醒钩子，
                    # 否则后续无法通过网络访问唤醒。
                    log.info(f"[{name}] 容器已暂停(非DPM)，DPM 接管并挂 DROP 唤醒规则")
                    _add_iptables_drop_rules(name)
                    state["is_paused_by_us"] = True
                    state["idle_seconds"] = 0
                    needs_save = True
                    continue

                if container.status == "paused" and state["is_paused_by_us"]:
                    if has_new_connection(name, ports):
                        unpause_container(name)
                        state["idle_seconds"] = 0
                        state["is_paused_by_us"] = False
                        needs_save = True
                    continue

                # --- running 状态：检测空闲超时 ---
                if container.status == "running":
                    has_active = False
                    for port_info in ports:
                        port = port_info.get("port", 80)
                        count = packet_counter.get_count(port) if packet_counter else 0
                        if count > 0:
                            has_active = True
                            packet_counter.reset_count(port)
                            break

                    if has_active:
                        state["idle_seconds"] = 0
                    else:
                        state["idle_seconds"] += CHECK_INTERVAL
                        if state["idle_seconds"] >= idle_timeout:
                            if sleep_mode == "stop":
                                log.info(f"[{name}] 空闲 {state['idle_seconds']}s，停止容器 (stop mode)")
                                stop_container(name)
                            else:
                                pause_container(name)
                            state["is_paused_by_us"] = True
                            needs_save = True
            if needs_save:
                self._save_state()

monitor = ContainerMonitor()

def _get_boot_time():
    """宿主机启动时间戳（秒）。优先 /proc/uptime，回退到 /proc/1/stat mtime。"""
    try:
        with open("/proc/uptime", "r") as f:
            uptime = float(f.read().split()[0])
        return time.time() - uptime
    except Exception:
        try:
            return os.path.getmtime("/proc/1/stat")
        except Exception:
            return None

def restore_after_reboot():
    """宿主机重启后恢复 DPM 托管的休眠容器为运行态。

    判定方式：state.json 的 _meta.last_boot 记录上次记录到的宿主机 boot 时间。
    - 无 last_boot（首次运行/升级）：只记录当前 boot，不恢复，避免误拉起用户主动停掉的容器
    - last_boot 与当前 boot 相同：DPM 自身重启，不是宿主机重启，跳过恢复
    - last_boot 与当前 boot 不同：宿主机重启过，把 is_paused_by_us=true 的托管容器
      exited -> start / paused -> unpause，恢复失败则重挂 iptables DROP 规则兜底
      （重启会清空 iptables，DROP 规则是"最可靠"的按需唤醒通道）。
    """
    boot = _get_boot_time()
    if boot is None:
        log.warning("[reboot] 无法获取宿主机 boot 时间，跳过开机恢复")
        return

    saved = monitor._load_state()
    meta = saved.get("_meta", {}) if isinstance(saved, dict) else {}
    last_boot = meta.get("last_boot")

    if last_boot is None:
        log.info(f"[reboot] 首次运行，记录 last_boot={boot:.0f}，跳过恢复")
        meta["last_boot"] = boot
        saved["_meta"] = meta
        try:
            with open(STATE_PATH, "w") as f:
                json.dump(saved, f)
        except Exception as e:
            log.warning(f"[reboot] 保存 last_boot 失败: {e}")
        return

    if abs(last_boot - boot) < 60:
        log.info(f"[reboot] 未检测到宿主机重启 (last_boot={last_boot:.0f}≈boot={boot:.0f})，跳过恢复")
        return

    log.info(f"[reboot] 检测到宿主机重启 (last_boot={last_boot:.0f} -> boot={boot:.0f})，恢复托管容器")
    restored = 0
    failed = []
    for name, state in monitor.container_states.items():
        if not state.get("is_paused_by_us", False):
            continue
        c = get_container(name)
        if not c:
            failed.append(name)
            continue
        if c.status == "exited":
            if start_container(name):
                log.info(f"[reboot] [{name}] 已从停机恢复 (start)")
                restored += 1
            else:
                log.warning(f"[reboot] [{name}] 启动失败，稍后重试")
                failed.append(name)
        elif c.status == "paused":
            if unpause_container(name):
                log.info(f"[reboot] [{name}] 已从暂停恢复 (unpause)")
                restored += 1
            else:
                log.warning(f"[reboot] [{name}] 唤醒失败，稍后重试")
                failed.append(name)
        else:
            log.info(f"[reboot] [{name}] 已是 {c.status}，无需恢复")
        state["is_paused_by_us"] = False
        state["idle_seconds"] = 0
        state["restored_from_reboot"] = True

    # 分轮重试：宿主机重启后 dockerd 需要数秒~数十秒 restore 容器，
    # 期间 Docker API 可能失败/404，一次尝试失败不代表容器有问题（2026-12-08 实测
    # 重启后 7/9 容器 start 失败、40 分钟后 dockerd 稳定才全部拉起）。
    retry_delays = [10, 20, 30, 60]  # 总等待 ~2 分钟
    for delay in retry_delays:
        if not failed:
            break
        log.info(f"[reboot] {len(failed)} 个容器恢复失败，{delay}s 后重试: {failed}")
        time.sleep(delay)
        pending, failed = failed, []
        for name in pending:
            state = monitor.container_states.get(name)
            c = get_container(name)
            if not c:
                failed.append(name)
                continue
            if c.status == "exited":
                if start_container(name):
                    log.info(f"[reboot] [{name}] 重试恢复成功 (start)")
                    restored += 1
                else:
                    failed.append(name)
            elif c.status == "paused":
                if unpause_container(name):
                    log.info(f"[reboot] [{name}] 重试恢复成功 (unpause)")
                    restored += 1
                else:
                    failed.append(name)
            else:
                log.info(f"[reboot] [{name}] 重试时已是 {c.status}，无需恢复")
            if state:
                state["is_paused_by_us"] = False
                state["idle_seconds"] = 0
                state["restored_from_reboot"] = True

    # 最终仍失败的：重挂 iptables DROP 规则，保证至少流量可唤醒
    for name in failed:
        log.warning(f"[reboot] [{name}] 重试后仍失败，重挂 iptables DROP 唤醒规则")
        _add_iptables_drop_rules(name)

    # 更新 last_boot 并落盘
    meta["last_boot"] = boot
    saved["_meta"] = meta
    try:
        with open(STATE_PATH, "w") as f:
            json.dump(saved, f)
    except Exception as e:
        log.warning(f"[reboot] 保存状态失败: {e}")
    monitor._save_state()
    log.info(f"[reboot] 恢复完成：{restored} 个容器恢复运行" +
             (f"，失败/未处理: {failed}" if failed else ""))

def monitor_loop():
    while monitor.running:
        try:
            monitor.run_check()
        except Exception as e:
            log.error(f"监控循环异常: {e}")
        time.sleep(CHECK_INTERVAL)

def event_handler_loop():
    """事件处理循环：立即唤醒休眠容器"""
    while monitor.running:
        try:
            # 等待事件队列有数据（超时 1 秒）
            with event_queue.condition:
                event_queue.condition.wait(timeout=1)

            # 获取所有待处理事件
            events = event_queue.get_all()
            if not events:
                continue

            log.info(f"[事件队列] 检测到流量，ports={list(events.keys())}")

            # 立即唤醒匹配的容器
            for port, container_names in events.items():
                for name, state in monitor.container_states.items():
                    # 检查容器是否在监听该端口
                    matching_ports = [p for p in state["ports"] if int(p.get("port", 0)) == port]
                    if matching_ports and state["is_paused_by_us"]:
                        log.info(f"[事件驱动] [{name}] 立即唤醒 (port={port})")
                        # 按实际容器状态选择唤醒方式（崩溃退出的容器需 start 而非 unpause）
                        c = get_container(name)
                        if c and c.status == "exited":
                            start_container(name)
                        elif c and c.status == "paused":
                            unpause_container(name)
                        else:
                            # 状态未知时按 sleep_mode 兜底
                            if state.get("sleep_mode", "pause") == "stop":
                                start_container(name)
                            else:
                                unpause_container(name)
                        state["idle_seconds"] = 0
                        state["is_paused_by_us"] = False
                        # 保存状态
                        monitor._save_state()
        
        except Exception as e:
            log.error(f"[事件处理] 异常: {e}")
        
        # 额外检查：所有休眠容器（exited=stop / paused=pause）也通过 iptables 规则检测
        try:
            for name, state in list(monitor.container_states.items()):
                if state.get("is_paused_by_us", False):
                    container = get_container(name)
                    if container:
                        if container.status == "exited" \
                                and has_new_connection(name, state.get("ports", [])):
                            log.info(f"[iptables 轮询] [{name}] 检测到流量，启动容器")
                            start_container(name)
                            state["idle_seconds"] = 0
                            state["is_paused_by_us"] = False
                            monitor._save_state()
                        elif container.status == "paused" \
                                and has_new_connection(name, state.get("ports", [])):
                            log.info(f"[iptables 轮询] [{name}] 检测到流量，唤醒容器")
                            unpause_container(name)
                            state["idle_seconds"] = 0
                            state["is_paused_by_us"] = False
                            monitor._save_state()
        except Exception as e:
            log.error(f"[iptables 轮询] 异常: {e}")

def has_new_connection(container_name, ports):
    """检查是否有新连接（优先检查 iptables DROP 规则命中数，再检查 packet counter）"""
    global packet_counter
    
    try:
        # 方法1: 检查 iptables DROP 规则命中（最可靠，不受 AF_PACKET 影响）
        if _check_iptables_drop_hit(container_name, ports):
            log.info(f"[{container_name}] iptables DROP 规则检测到流量")
            return True
        
        # 方法2: 检查 packet counter（AF_PACKET 嗅探）
        if packet_counter:
            for port_info in ports:
                port = int(port_info.get("port", 0))
                if port in packet_counter.ports:
                    count = packet_counter.get_count(port)
                    if count > 0:
                        packet_counter.reset_count(port)
                        log.info(f"[{container_name}] 检测到流量 (port={port}, packets={count})")
                        return True
        
        return False
    except Exception as e:
        log.debug(f"[{container_name}] 检查流量失败: {e}")
        return False


# 跟踪 iptables DROP 规则的历史命中数，避免重复唤醒
_iptables_drop_counts = {}

def _check_iptables_drop_hit(container_name, ports):
    """检查 iptables DROP 规则是否有新命中"""
    global _iptables_drop_counts
    try:
        result = subprocess.run(
            ["iptables", "-L", "INPUT", "-n", "-v", "-x"],
            capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.split("\n"):
            parts = line.strip().split()
            if len(parts) >= 8 and parts[2] == "DROP":
                try:
                    pkts = int(parts[0])
                    dport_part = parts[-1]  # 例如 dpt:9443
                    if dport_part.startswith("dpt:"):
                        rule_port = int(dport_part.split(":")[1])
                        for port_info in ports:
                            if int(port_info.get("port", 0)) == rule_port:
                                key = f"{container_name}:{rule_port}"
                                last = _iptables_drop_counts.get(key, 0)
                                if pkts > last:
                                    _iptables_drop_counts[key] = pkts
                                    log.info(f"[{container_name}] iptables 规则新命中 (port={rule_port}, pkts={pkts}, last={last})")
                                    return True
                                break
                except (ValueError, IndexError):
                    continue
        return False
    except Exception as e:
        log.debug(f"iptables 检查失败: {e}")
        return False

def _has_new_connection_conntrack(container_name, ports):
    try:
        for port_info in ports:
            port = port_info.get("port", 80)
            proto = port_info.get("proto", "tcp")
            result = subprocess.run(
                ["conntrack", "-L", "-p", proto, "--state", "NEW", "-d", f":{port}"],
                capture_output=True, text=True, timeout=5
            )
            lines = result.stdout.strip().split("\n")
            if lines and lines[0]:
                if any("NEW" in line for line in lines):
                    log.info(f"[{container_name}] 检测到新连接 (port={port}/{proto})")
                    return True
        return False
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False

# ========== Web API ==========

@app.route("/")
def index():
    try:
        return send_from_directory(os.path.dirname(__file__), "templates/index.html")
    except FileNotFoundError:
        return make_response("Template not found", 404)

# ========== 启动 ==========

monitor.update_config(MONITORED_CONTAINERS)
# 宿主机重启后恢复 DPM 托管的休眠容器（stop -> start / pause -> unpause）
restore_after_reboot()
init_packet_counter()

# 启动事件处理线程（立即唤醒）
event_thread = threading.Thread(target=event_handler_loop, daemon=True)
event_thread.start()

# 启动监控循环（轮询检查空闲超时）
t = threading.Thread(target=monitor_loop, daemon=True)
t.start()

log.info(f"Docker Pause Manager 启动完成，监听 http://{LISTEN_HOST}:{LISTEN_PORT}")
log.info(f"监控 {len(MONITORED_CONTAINERS)} 个容器，空闲超时 {DEFAULT_IDLE_TIMEOUT}s，检查间隔 {CHECK_INTERVAL}s")
if packet_counter:
    log.info(f"AF_PACKET 包嗅探已启动，监听端口 {sorted(packet_counter.ports)}，接口 {NETWORK_INTERFACE}")
log.info("事件驱动唤醒已启用，检测到流量立即唤醒容器")

if __name__ == "__main__":
    app.run(host=LISTEN_HOST, port=LISTEN_PORT, debug=False)