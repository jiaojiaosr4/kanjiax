# nettest.py - 检查本机到淘宝 / 京东网关的加密连接
# 不使用任何密钥，只测试网络。把输出结果贴给 Claude 即可。

import socket
import ssl
import sys
import urllib.request

HOSTS = [
    ("eco.taobao.com", "淘宝联盟网关"),
    ("api.jd.com", "京东联盟网关"),
    ("www.baidu.com", "对照组：普通网站"),
]

print("Python 版本:", sys.version.split()[0], "| OpenSSL:", ssl.OPENSSL_VERSION)
print("系统代理设置:", urllib.request.getproxies() or "无")
print()

for host, label in HOSTS:
    try:
        ip = socket.gethostbyname(host)
    except Exception as error:
        print(f"[域名解析失败] {host}（{label}）: {error}")
        continue
    try:
        sock = socket.create_connection((host, 443), timeout=20)
        with ssl.create_default_context().wrap_socket(sock, server_hostname=host) as tls:
            print(f"[正常] {host}（{label}） IP={ip} 协议={tls.version()}")
    except Exception as error:
        print(f"[失败] {host}（{label}） IP={ip}\n       {type(error).__name__}: {error}")

print()
input("检测完成，按回车键退出")
