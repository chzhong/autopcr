from re import search
from urllib.parse import urlsplit
from pydantic import ValidationError

from ..model.error import PanicError

from .base import Container
from ..model.modelbase import *
from ..model.sdkrequests import SourceIniGetMaintenanceStatusRequest, SourceIniIndexRequest
from asyncio import Lock
from typing import Tuple, TypeVar
from msgpack import packb, unpackb
from ..util import aiorequests, freqlimiter
from random import randint
from json import loads
from hashlib import md5
from Crypto.Cipher import AES
from base64 import b64encode, b64decode
from .sdkclient import sdkclient
from ..constants import CLIENT_VERSION_CACHE, DEFAULT_APP_VERSION, refresh_headers, DEBUG_LOG, MAX_API_RUNNING
import time, datetime
import json
from ..util.logger import instance as logger


def _store_url_hint(value: object) -> str:
    if not isinstance(value, str) or not value:
        return '空字符串' if value == '' else type(value).__name__
    try:
        url = urlsplit(value)
    except ValueError:
        return '无效 URL'
    # 只记录域名和末尾路径段，排查 APK 文件名格式时不需要查询参数。
    return f'{url.hostname or "-"}/{url.path.rsplit("/", 1)[-1][:160]}'


def _log_client_version_response(endpoint: str, payload: object):
    root = payload if isinstance(payload, dict) else {}
    headers = root.get('data_headers')
    headers = headers if isinstance(headers, dict) else {}
    data = root.get('data')
    data = data if isinstance(data, dict) else {}
    error = data.get('server_error')
    store_urls = {
        section: _store_url_hint(fields['store_url'])
        for section, fields in (('data_headers', headers), ('data', data), ('root', root))
        if 'store_url' in fields
    }
    server_status = error.get('status') if isinstance(error, dict) else None
    logger.info('[client-version] 响应 endpoint=%s result_code=%r server_status=%r store_url=%r',
                endpoint, headers.get('result_code'), server_status, store_urls)


class ApiException(Exception):

    def __init__(self, message, status, result_code):
        super().__init__(message)
        self.status = status
        self.result_code = result_code

class NetworkException(Exception):
    pass

TResponse = TypeVar('TResponse', bound=ResponseBase, covariant=True)

class staticproperty:
    def __init__(self, func):
        self.fget = func
    def __get__(self, instance, owner):
        return self.fget()

class apiclient(Container["apiclient"]):
    _server_time: int = 0
    _local_time: float = 0.0
    viewer_id: int = 0
    servers: list = [] #['https://l3-prod-all-gs-gzlj.bilibiligame.net/']
    active_server: int = 0
    _requestid: str = ''
    _sessionid: str=  ''
    def __init__(self, sdk: sdkclient):
        super().__init__()
        self._headers = sdk.header()
        self.servers = [
            sdk.apiroot
        ]
        self._lck = Lock()

    @staticproperty
    def time() -> int:
        return int(time.time() - apiclient._local_time + apiclient._server_time)
        
    @staticproperty
    def datetime() -> datetime.datetime:
        return datetime.datetime.fromtimestamp(apiclient.time)
        
    @property
    def user_name(self) -> str: ...

    @staticmethod
    def _createkey() -> bytes:
        return bytes([ord('0123456789abcdef'[randint(0, 15)]) for _ in range(32)])
    @staticmethod
    def _add_to_16(b: bytes) -> bytes:
        n = len(b) % 16
        n = n // 16 * 16 - n + 16
        return b + (n * bytes([n]))

    @staticmethod
    def _encrypt(data: bytes, key: bytes) -> bytes:
        aes = AES.new(key, AES.MODE_CBC, b'7Fk9Lm3Np8Qr4Sv2')
        return aes.encrypt(apiclient._add_to_16(data)) + key
    @staticmethod
    def _decrypt(data: bytes) -> Tuple[bytes, bytes]:
        data = b64decode(data.decode('utf8'))
        aes = AES.new(data[-32:], AES.MODE_CBC, b'7Fk9Lm3Np8Qr4Sv2')
        return aes.decrypt(data[:-32]), data[-32:]

    @staticmethod
    def _pack(data: object, key: bytes) -> bytes:
        return apiclient._encrypt(packb(data, use_bin_type=False), key)
    @staticmethod
    def _unpack(data: bytes):
        dec, key = apiclient._decrypt(data)
        return unpackb(dec[:-dec[-1]], strict_map_key=False), key

    @staticmethod
    def _no_null_key(obj):
        if type(obj) == dict:
            if None in obj and not [1 for k in obj if type(k) is not int and k is not None]:
                return [apiclient._no_null_key(v1) for k1, v1 in sorted(((k, v) for k, v in obj.items() if k is not None), key=lambda x: x[0])]
            return {k: apiclient._no_null_key(v) for k, v in obj.items() if k is not None}
        elif type(obj) == list:
            return [apiclient._no_null_key(v) for v in obj]
        else:
            return obj

    @freqlimiter.RunningLimiter(MAX_API_RUNNING)
    async def _request_internal(self, request: Request[TResponse]) -> TResponse:
        if not request: return None
        logger.info(f'{self.user_name} requested {request.__class__.__name__} at /{request.url}')
        key = apiclient._createkey()
        request.viewer_id = b64encode(apiclient._encrypt(str(self.viewer_id).encode('utf8'), key)).decode('ascii') if request.crypted else str(self.viewer_id)

        urlroot = self.servers[self.active_server]
        version_check = isinstance(request, (SourceIniIndexRequest, SourceIniGetMaintenanceStatusRequest))
        if version_check:
            logger.info('[client-version] 请求 endpoint=%s server=%s device=%s app_ver=%r default=%s',
                        request.url, _store_url_hint(urlroot), self._headers.get('DEVICE'),
                        self._headers.get('APP-VER'), DEFAULT_APP_VERSION)
        
        http_status = None
        stage = '请求'
        try:
            resp = await aiorequests.post(urlroot + request.url, data=apiclient._pack(request.model_dump(by_alias=True), key) if request.crypted else
                request.model_dump_json(by_alias=True).encode('utf8'), headers=self._headers, timeout=10)

            http_status = resp.status_code
            if http_status != 200:
                raise NetworkException

            stage = '读取响应'
            response0 = await resp.content
            apiclient._local_time = time.time()

            stage = '解析响应'
            response0 = apiclient._unpack(response0)[0] if request.crypted else loads(response0)
        except BaseException as error:
            if version_check:
                logger.warning('[client-version] %s失败 endpoint=%s http_status=%s error=%s',
                               stage, request.url, http_status, type(error).__name__)
            raise NetworkException

        if version_check:
            _log_client_version_response(request.url, response0)

        cls = request.response_type

        response1 = apiclient._no_null_key(response0)

        if DEBUG_LOG:
            with open('req.log', 'a') as fp:
                fp.write(f'{self.user_name} requested {request.__class__.__name__} at /{request.url}\n')
                fp.write(json.dumps(self._headers, indent=4, ensure_ascii=False) + '\n')
                fp.write(json.dumps(json.loads(request.model_dump_json(by_alias=True)), indent=4, ensure_ascii=False) + '\n')
                fp.write(f'response from {urlroot}\n')
                fp.write(json.dumps(dict(resp.headers), indent=4, ensure_ascii=False) + '\n')
                fp.write(json.dumps(response0, indent=4, ensure_ascii=False) + '\n')

        try:
            response: Response[TResponse] = Response[cls].model_validate(response1)
        except ValidationError as error:
            if version_check:
                logger.warning('[client-version] 响应字段校验失败 endpoint=%s errors=%d',
                               request.url, len(error.errors()))
            raise

        # with open('req.log', 'a') as fp:
           # fp.write(f'{self.name} requested {request.__class__.__name__} at /{request.url}\n')
           # fp.write(json.dumps(json.loads(request.model_dump_json(by_alias=True)), indent=4, ensure_ascii=False) + '\n')
           # fp.write(json.dumps(json.loads(response.model_dump_json(by_alias=True)), indent=4, ensure_ascii=False) + '\n')

        if response.data_headers.servertime:
            apiclient._server_time = response.data_headers.servertime
        else:
            apiclient._server_time = apiclient._local_time
            
        if response.data_headers.sid:
            t = md5()
            t.update((response.data_headers.sid + 'c!SID!n').encode('utf8'))
            self._headers['SID'] = t.hexdigest()

        if response.data_headers.request_id:
            self._headers['REQUEST-ID'] = response.data_headers.request_id

        if response.data_headers.viewer_id:
            self.viewer_id = int(response.data_headers.viewer_id)

        if isinstance(request, SourceIniGetMaintenanceStatusRequest) and 'store_url' in response0['data_headers']:
            store_url = response0['data_headers']['store_url']
            match = search(r'(?<=gzlj_)(\d+\.\d+\.\d+)', store_url) if isinstance(store_url, str) else None
            if not match:
                logger.warning('[client-version] 无法从安装包地址提取版本 app_ver=%r store_url=%r',
                               self._headers.get('APP-VER'), _store_url_hint(store_url))
                raise ValueError("无法解析版本号，请手动修改 constants.py 的 DEFAULT_APP_VERSION")
            version = match.group(1)
            try:
                refresh_headers(version)
            except OSError as error:
                logger.warning('[client-version] 缓存写入失败 version=%s path=%s error=%s errno=%s',
                               version, CLIENT_VERSION_CACHE, type(error).__name__, error.errno)
                raise
            self._headers['APP-VER'] = version
            logger.info('[client-version] 版本已更新至 %s path=%s', version, CLIENT_VERSION_CACHE)
            raise ApiException(f"版本已更新:{version}",
                               response.data.server_error.status,
                               response.data_headers.result_code
                               )


        if response.data and response.data.server_error:
            logger.error(f'pcrclient: /{request.url} api failed={response.data_headers.result_code} {response.data.server_error}')
            logger.error(f'{self.user_name} requested {request.__class__.__name__} at /{request.url}\n')
            logger.error(json.dumps(self._headers, indent=4, ensure_ascii=False) + '\n')
            logger.error(json.dumps(json.loads(request.model_dump_json(by_alias=True)), indent=4, ensure_ascii=False) + '\n')
            logger.error(f'response from {urlroot}\n')
            logger.error(json.dumps(dict(resp.headers), indent=4, ensure_ascii=False) + '\n')
            logger.error(json.dumps(response0, indent=4, ensure_ascii=False) + '\n')

            if response.data_headers.result_code == 203:
                raise PanicError(f"{response.data.server_error.message}")

            self.active_server = (self.active_server + 1) % len(self.servers)

            if "维护" in response.data.server_error.message:
                try:
                    response.data.server_error.message = response.data.maintenance_message
                except:
                    pass

            raise ApiException(response.data.server_error.message,
                response.data.server_error.status,
                response.data_headers.result_code
            )
        return response.data

    async def request(self, request: Request[TResponse]) -> TResponse:
        async with self._lck:
            return await self._request_internal(request)
