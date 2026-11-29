"""Прокси для сетевых запросов плагина.

Плагин качает данные (Geofabrik, DEM, Sonny) напрямую через urllib,
минуя настройки QGIS, поэтому прокси задаётся здесь: кнопка в шапке
панели открывает диалог, а этот модуль ставит глобальный opener urllib
и прокси Qt для запросов самого QGIS. Поддержаны HTTP и SOCKS5 —
рукопожатие SOCKS5 реализовано внутри, без сторонних зависимостей.
"""

import http.client
import os
import socket
import struct
import urllib.parse
import urllib.request
from dataclasses import dataclass

from qgis.PyQt.QtCore import QSettings

from . import i18n, net

TYPES = ("socks5", "http")


class ProxyError(RuntimeError):
    """Прокси не смог выполнить запрос."""


@dataclass
class ProxyConfig:
    enabled: bool = False
    ptype: str = "socks5"
    host: str = ""
    port: int = 1080
    login: str = ""
    password: str = ""
    # Помнить ли пароль в настройках.  По умолчанию пароль живёт только
    # в памяти до перезапуска QGIS: в файле настроек он лежит открытым
    # текстом.
    remember_password: bool = False

    def address(self):
        return f"{self.host}:{self.port}"

    def http_url(self):
        """URL для ProxyHandler HTTP-прокси."""
        auth = ""
        if self.login:
            auth = urllib.parse.quote(self.login, safe="")
            if self.password:
                auth += f":{urllib.parse.quote(self.password, safe='')}"
            auth += "@"
        return f"http://{auth}{self.host}:{self.port}"


def _settings(store=None):
    return store if store is not None else QSettings(*i18n.SETTINGS_GROUP)


def _port(value, default=1080):
    """Порт из настроек: некорректное значение не роняет плагин."""
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return port if 0 < port < 65536 else default


def load(store=None):
    """Конфигурация прокси из настроек."""
    settings = _settings(store)
    return ProxyConfig(
        enabled=settings.value("proxy/enabled", False, type=bool),
        ptype=settings.value("proxy/type", "socks5"),
        host=settings.value("proxy/host", ""),
        port=_port(settings.value("proxy/port", 1080)),
        login=settings.value("proxy/login", ""),
        password=settings.value("proxy/password", ""),
        remember_password=settings.value(
            "proxy/remember_password", False, type=bool
        ),
    )


def save(config, store=None):
    """Сохраняет конфигурацию прокси.

    Пароль пишется только если пользователь просит его запомнить: в
    файле настроек он лежит открытым текстом.
    """
    settings = _settings(store)
    settings.setValue("proxy/enabled", config.enabled)
    settings.setValue("proxy/type", config.ptype)
    settings.setValue("proxy/host", config.host)
    settings.setValue("proxy/port", config.port)
    settings.setValue("proxy/login", config.login)
    settings.setValue(
        "proxy/remember_password", bool(config.remember_password)
    )
    if config.remember_password:
        settings.setValue("proxy/password", config.password)
    else:
        settings.remove("proxy/password")
    settings.sync()


def _recvn(sock, count):
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ProxyError("SOCKS5: соединение оборвано")
        data += chunk
    return data


def _socks5_connect(config, dest_host, dest_port, timeout):
    """TCP-сокет до dest через SOCKS5-рукопожатие (RFC 1928)."""
    timeout = timeout or net.DEFAULT_TIMEOUT
    sock = socket.create_connection((config.host, config.port),
                                    timeout=timeout)
    try:
        sock.settimeout(timeout)
        methods = [0x00]
        if config.login:
            methods.append(0x02)
        sock.sendall(b"\x05" + bytes([len(methods)]) + bytes(methods))
        version, method = _recvn(sock, 2)
        if version != 0x05:
            raise ProxyError(
                f"SOCKS5: прокси ответил версией {version}, а не 5"
            )
        if method == 0xFF:
            raise ProxyError("SOCKS5: прокси не принял метод авторизации")
        if method == 0x02:
            user = config.login.encode("utf-8")
            password = config.password.encode("utf-8")
            if len(user) > 255 or len(password) > 255:
                raise ProxyError("SOCKS5: логин или пароль длиннее 255 байт")
            sock.sendall(b"\x01" + bytes([len(user)]) + user
                         + bytes([len(password)]) + password)
            if _recvn(sock, 2)[1] != 0x00:
                raise ProxyError("SOCKS5: неверный логин или пароль")
        host = dest_host.encode("idna")
        if len(host) > 255:
            raise ProxyError("SOCKS5: имя хоста длиннее 255 байт")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host
                     + struct.pack(">H", dest_port))
        reply = _recvn(sock, 4)
        if reply[1] != 0x00:
            raise ProxyError(f"SOCKS5: прокси вернул ошибку {reply[1]}")
        atyp = reply[3]
        if atyp == 0x01:
            _recvn(sock, 4)
        elif atyp == 0x03:
            _recvn(sock, _recvn(sock, 1)[0])
        elif atyp == 0x04:
            _recvn(sock, 16)
        else:
            # Неизвестный тип адреса: дальше читать нечего, и сокет
            # вернулся бы с непрочитанным адресом.
            raise ProxyError(f"SOCKS5: неизвестный тип адреса {atyp}")
        _recvn(sock, 2)  # порт привязки
        return sock
    except Exception:
        sock.close()
        raise


def probe(config, timeout=2.0):
    """Проверяет, что прокси принимает соединения.

    Для HTTP достаточно TCP: ответ прокси на запрос зависит от внешней
    сети, а значок должен показывать доступность самого прокси.  Для
    SOCKS5 выполняется приветствие (и авторизация), чтобы открытый порт
    другого сервиса не считался рабочим прокси.
    """
    if not config.enabled or not config.host:
        return False
    try:
        sock = socket.create_connection(
            (config.host, int(config.port)), timeout=timeout
        )
    except (OSError, ValueError):
        return False
    try:
        if config.ptype != "socks5":
            return True
        sock.settimeout(timeout)
        methods = [0x00]
        if config.login:
            methods.append(0x02)
        sock.sendall(b"\x05" + bytes([len(methods)]) + bytes(methods))
        version, method = _recvn(sock, 2)
        if version != 0x05:
            return False
        if method == 0xFF:
            return False
        if method == 0x02:
            user = config.login.encode("utf-8")
            password = config.password.encode("utf-8")
            if len(user) > 255 or len(password) > 255:
                return False
            sock.sendall(b"\x01" + bytes([len(user)]) + user
                         + bytes([len(password)]) + password)
            if _recvn(sock, 2)[1] != 0x00:
                return False
            return True
        return method == 0x00
    except (OSError, ProxyError, UnicodeError):
        return False
    finally:
        sock.close()


class _SocksHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port=None, timeout=None, proxy=None, **kwargs):
        super().__init__(host, port=port, timeout=timeout, **kwargs)
        self._proxy = proxy

    def connect(self):
        self.sock = _socks5_connect(self._proxy, self.host, self.port,
                                    self.timeout)


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, timeout=None, proxy=None, **kwargs):
        super().__init__(host, port=port, timeout=timeout, **kwargs)
        self._proxy = proxy

    def connect(self):
        raw = _socks5_connect(self._proxy, self.host, self.port, self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


class _Socks5Handler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    """urllib-обработчик, соединяющийся через SOCKS5.

    Наследует HTTPHandler и HTTPSHandler, чтобы build_opener не добавлял
    стандартные обработчики: иначе запрос обрабатывает HTTPHandler и идёт
    напрямую, минуя прокси.
    """

    def __init__(self, config, debuglevel=0):
        urllib.request.AbstractHTTPHandler.__init__(self, debuglevel)
        self._config = config
        self._context = None

    def http_open(self, request):
        return self.do_open(self._http_class, request)

    def https_open(self, request):
        return self.do_open(self._https_class, request, context=self._context)

    def _http_class(self, host, **kwargs):
        return _SocksHTTPConnection(host, proxy=self._config, **kwargs)

    def _https_class(self, host, **kwargs):
        return _SocksHTTPSConnection(host, proxy=self._config, **kwargs)


def _handlers(config):
    if not config.enabled:
        return []
    if config.ptype == "socks5":
        return [_Socks5Handler(config)]
    if config.ptype == "http":
        return [urllib.request.ProxyHandler({
            "http": config.http_url(),
            "https": config.http_url(),
        })]
    return []


# Прежние настройки прокси, которые плагин поставил сам: при выключении
# их надо вернуть, иначе QGIS продолжит ходить через старый прокси.
_qt_proxy_saved = None
_qt_proxy_active = False
_gdal_proxy_saved = None
_gdal_proxy_active = False


def _apply_qt_proxy(config):
    """Тот же прокси для сокетов Qt (слои WMS и прочие запросы QGIS)."""
    global _qt_proxy_saved, _qt_proxy_active
    from qgis.PyQt.QtNetwork import QNetworkProxy
    if not config.enabled:
        if _qt_proxy_active:
            QNetworkProxy.setApplicationProxy(
                _qt_proxy_saved if _qt_proxy_saved is not None
                else QNetworkProxy()
            )
            _qt_proxy_saved = None
            _qt_proxy_active = False
        # Штатную настройку прокси QGIS не трогаем, если плагин её не
        # менял: иначе сбросили бы настройку пользователя.
        return
    kinds = {
        "http": QNetworkProxy.HttpProxy,
        "socks5": QNetworkProxy.Socks5Proxy,
    }
    kind = kinds.get(config.ptype)
    if kind is None:
        return
    if not _qt_proxy_active:
        _qt_proxy_saved = QNetworkProxy.applicationProxy()
        _qt_proxy_active = True
    proxy = QNetworkProxy(kind, config.host, int(config.port),
                          config.login, config.password)
    QNetworkProxy.setApplicationProxy(proxy)


def gdal_proxy_url(config):
    """Адрес прокси для GDAL (его /vsicurl/ не знает про urllib).

    Для SOCKS5 — схема ``socks5h``: имя хоста разрешает прокси.  С простым
    ``socks5`` curl резолвит локально, и при выходе только через прокси
    чтение DEM падает на «Could not resolve host».
    """
    if not config.enabled or not config.host:
        return ""
    scheme = "socks5h" if config.ptype == "socks5" else "http"
    auth = ""
    if config.login:
        auth = urllib.parse.quote(config.login, safe="")
        if config.password:
            auth += f":{urllib.parse.quote(config.password, safe='')}"
        auth += "@"
    return f"{scheme}://{auth}{config.host}:{config.port}"


def _apply_gdal_proxy(config):
    """Прокси для GDAL: DEM читается через /vsicurl/ мимо urllib.

    Без этой настройки чтение DEM идёт напрямую, и при выходе только
    через прокси скачивание рельефа падает.  Прежнее значение
    сохраняется: при выключении прокси настройка пользователя или
    другого плагина возвращается.
    """
    global _gdal_proxy_saved, _gdal_proxy_active
    url = gdal_proxy_url(config)
    try:
        from osgeo import gdal
    except Exception:  # noqa: BLE001 - GDAL может быть недоступен
        gdal = None
    if url:
        if not _gdal_proxy_active:
            _gdal_proxy_saved = (
                os.environ.get("GDAL_HTTP_PROXY"),
                gdal.GetConfigOption("GDAL_HTTP_PROXY") if gdal else None,
            )
            _gdal_proxy_active = True
        os.environ["GDAL_HTTP_PROXY"] = url
    else:
        if _gdal_proxy_active:
            environment, option = _gdal_proxy_saved or (None, None)
            if environment is None:
                os.environ.pop("GDAL_HTTP_PROXY", None)
            else:
                os.environ["GDAL_HTTP_PROXY"] = environment
            if gdal is not None:
                gdal.SetConfigOption("GDAL_HTTP_PROXY", option)
            _gdal_proxy_saved = None
            _gdal_proxy_active = False
        # Прокси не наш — чужую настройку не трогаем.
        return
    if gdal is not None:
        gdal.SetConfigOption("GDAL_HTTP_PROXY", url)


def apply(config=None):
    """Ставит прокси для urllib, opener источников DEM и сокетов Qt."""
    if config is None:
        config = load()
    # Сообщения о сетевых сбоях подсказывают про прокси только тогда,
    # когда он действительно включён.
    net.set_proxy_label(
        config.address() if config.enabled and config.host else ""
    )
    handlers = _handlers(config)
    net.install(urllib.request.build_opener(*handlers))
    # dem_sources держит собственный opener (мультиадресный HTTPS).
    try:
        from . import dem_sources

        # Обработчик прокси должен идти раньше мультиадресного:
        # urllib берёт первый подходящий обработчик, иначе SOCKS5
        # для HTTPS не применяется.
        dem_sources._OPENER = net.guard(urllib.request.build_opener(
            *handlers, dem_sources._MultiAddressHTTPSHandler()))
    except Exception:  # noqa: BLE001 - без QGIS/Qt модуля не будет
        pass
    _apply_gdal_proxy(config)
    # Смена прокси — повод попробовать сеть заново.
    net.reset()
    try:
        from . import geofabrik

        # Размеры карт из кэша брались без прокси: после смены прокси
        # они могут быть другими.
        geofabrik.clear_size_cache()
    except Exception:  # noqa: BLE001 - без QGIS/Qt модуля не будет
        pass
    try:
        _apply_qt_proxy(config)
    except Exception:  # noqa: BLE001 - Qt-сокеты необязательны для тестов
        pass
    return config
