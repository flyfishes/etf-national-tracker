import os
import time
from datetime import datetime, timedelta
import random
import logging
import threading
from typing import List, Dict, Any, Callable, Tuple
import httpx
from concurrent.futures import ThreadPoolExecutor, as_completed
import asyncio

# Set up logging for clearer visualization
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] (%(threadName)s) %(message)s"
)
logger = logging.getLogger("ProxyManager")
# 屏蔽 httpx 的所有 INFO 和 DEBUG 级网络请求日志
logging.getLogger("httpx").setLevel(logging.WARNING)

class ProxyManager:
    """
    管理代理文件的加载、动态验证、以及定期自动更新可用代理池。
    """
    def __init__(self, file_path: str, force_url: bool=False, check_interval: int = 300, max_valid_proxy=50, test_url: str = "https://httpbin.org/ip", timeout: float = 5.0):
        self.file_path = file_path
        self.check_interval = check_interval
        self.test_url = test_url
        self.timeout = timeout
        self.max_valid_proxy = max_valid_proxy
        self.max_age_hours = 4 #proxy文件最大时效4小时
        
        self.raw_proxies: List[str] = []
        self.valid_proxies: List[str] = []
        self.valid_proxies_remain: List[str] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        
        # 初始加载与验证
        need_check = self.load_proxies_from_file(force_url)        
        if need_check:
            self.refresh_proxies()

        # 启动后台定期检查线程
        self._check_thread = threading.Thread(target=self._periodic_check, daemon=True, name="ProxyAutoChecker")
        self._check_thread.start()

        
    def load_proxies_from_file(self, force_url:bool = False)->bool:
        """从文本文件中读取代理列表. force_url: True强制从url获取"""
        
        def _is_valid_file(file_path,max_age_hours):
            if os.path.exists(file_path):
                # 检查是否超过4小时有效期
                mtime = os.path.getmtime(file_path)
                last_modified = datetime.fromtimestamp(mtime)
                age_hours = (datetime.now() - last_modified).total_seconds() / 3600
                
                if age_hours > max_age_hours:
                    return False#, f"文件过旧 ({age_hours:.1f} 小时前修改)"
                else:
                    return True#, f"文件有效 ({age_hours:.1f} 小时前修改)"
            else:
                return False#, "file not exists"
                
        need_check = True
        if force_url or not _is_valid_file(self.file_path,self.max_age_hours):
            proxies=[]
            logger.warning(f"代理文件 {self.file_path} 不存在或已过期，从默认cdn获取:https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list")
            status_code, proxies=self.load_proxies_from_url()
            if len(proxies)>0:
                with open(self.file_path, "w", encoding="utf-8") as f:
                    for proxy in proxies:                    
                        f.write(f"{proxy}\n")
        
        with self._lock:
            proxies = []
            valid_proxies=[]
            num=0
            valid_file_path = f"{self.file_path}-valid.txt"
            if os.path.exists(valid_file_path):
                with open(valid_file_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#"):
                            valid_proxies.append(line)
            with open(self.file_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        proxies.append(line)

            if len(valid_proxies)>=self.max_valid_proxy and _is_valid_file(valid_file_path,self.max_age_hours):
                self.valid_proxies = valid_proxies.copy()
                need_check = False
            
            filter_raw_proxies = [p for p in proxies if p not in valid_proxies]
            self.raw_proxies = valid_proxies.copy()
            self.raw_proxies.extend( filter_raw_proxies )   #list(set(proxies)) # 去重
            #self.raw_proxies = random.sample(proxies, len(proxies))            
            logger.info(f"从文件加载了 {len(valid_proxies)}/{len(self.raw_proxies)} 个已/待验证代理。验证地址：{self.test_url}")                    
        return need_check if not force_url else True
            
    def load_proxies_from_url(self,urlist:list[str]=None)->(int,str):
        proxy_listrul=['https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/http/data.txt',
                    'https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/socks5/data.txt']
                  #  'https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/socks4/data.txt']
        try:
            proxy_list=[]
            with httpx.Client() as client:
                ulist = proxy_listrul if urlist is None or len(urlist)==0 else urlist
                for url in ulist:    
                    response = client.request("GET", url)
                    if response.status_code == 200:
                        proxy_list.extend(response.text.split())
                return response.status_code,proxy_list
        except Exception as e:
            logger.error(f"请求失败:[{response.status_code}] {e}")
            return 999, e
        
    def _check_single_proxy(self, proxy_url: str) -> str | None:
        """验证单个代理"""
        '''timeout_config = httpx.Timeout(
            timeout=self.timeout,      # 默认全局超时（例如 3.0 或 5.0 秒）
            connect=3.0,               # 严格限制建立 TCP 连接不能超过 3 秒（最容易卡死的地方）
            read=3.0,         # 读取数据超时
            write=3.0,        # 写入数据超时
            pool=3.0                   # 连接池等待超时
            )'''
            
        try:
            # 将 proxies= 替换为 proxy=，直接传入代理字符串
            #logger.info(proxy_url)
            #st1=time.time()
            with httpx.Client(proxy=proxy_url, timeout=self.timeout, follow_redirects=True) as client:
                #logger.info(f"{proxy_url}")
                response = client.get(self.test_url)
                #logger.info(f"{proxy_url}:{time.time()-st1}")
                if response.status_code == 404 or (response.status_code == 200 and "origin" in response.text):
                    return proxy_url
        except Exception as e:
            #logger.error(e)
            pass
        return None

    def refresh_proxies1(self, max_workers: int = 50):
        """并发验证代理列表并更新可用代理池"""
        if not self.raw_proxies:
            logger.warning("待验证代理池为空，请检查代理文件内容。")
            with self._lock:
                self.valid_proxies = []
            return

        logger.info(f"开始验证 {self.max_valid_proxy}/{len(self.raw_proxies)} 个代理...")
        temp_valid = []
        
        executor = ThreadPoolExecutor(max_workers=max_workers,thread_name_prefix="checkProxy")
        try:
            future_to_proxy = {
                executor.submit(self._check_single_proxy, proxy): proxy 
                for proxy in self.raw_proxies
            }
            valid_count = 0
            i=0
            for future in as_completed(future_to_proxy):
                res = future.result()
                if res:
                    temp_valid.append(res)
                    valid_count += 1
                    logger.debug(f"[+] 代理验证成功: {res}")
                
                i+=1
                if i%100==0:
                    logger.info(f"已验证：{valid_count}/{i}")

                if valid_count >= self.max_valid_proxy:
                    logger.info(f"[+] 代理验证达到最大有效值{valid_count}，退出后续验证。")
                    for idx,f in enumerate(future_to_proxy):
                        f.cancel()
                    #executor.shutdown(wait=False)   #中止其余线程
                    break
        except Exception as e:
            logger.warning(f"ThreadPoolExecutor: {e}")
            executor.shutdown(wait=True)
        
        with self._lock:
            self.valid_proxies = temp_valid
            if len(temp_valid)>0:
                with open(f"{self.file_path}-valid.txt", "w", encoding="utf-8") as f:
                    for proxy in temp_valid:                    
                        f.write(f"{proxy}\n")
            logger.info(f"验证完成。当前可用代理总数: {len(self.valid_proxies)}/{len(self.raw_proxies)}")
        
        #count = sum(1 for t in threading.enumerate() if t.name.startswith('checkProxy'))
        #logger.info(f"剩余验证线程数：{count}")
        

    def _periodic_check(self):
        """后台定期自动检查线程体"""
        logger.info(f"后台定期自动检查线程启动")     
        while True:
            # 每隔 check_interval 秒检查一次，使用小周期 sleep 使得能够快速响应停止信号
            elapsed = 0
            while elapsed < self.check_interval:
                if self._stop_event.is_set():
                    break
                time.sleep(1)
                elapsed += 1
                
            # 每次检查前，尝试重新加载文件（以便中途手动追加代理）
            if not self._stop_event.is_set() :
                self.load_proxies_from_file()
                self.refresh_proxies()      
            else:
                break
        logger.info(f"后台定期自动检查线程退出")        
   
    def get_valid_proxy_count(self) -> int:
        with self._lock:
            return len(self.valid_proxies)

    def get_random_proxy(self) -> str | None:
        """线程安全地随机获取一个可用代理"""
        with self._lock:
            if not self.valid_proxies:
                return None
            if not self.valid_proxies_remain:
                self.valid_proxies_remain = self.valid_proxies.copy()
                random.shuffle(self.valid_proxies_remain)
                logger.info(f"自动打乱随机代理") 
            return self.valid_proxies_remain.pop()

    def stop(self):
        """关闭自动检查器"""
        self._stop_event.set()
        logger.info("代理管理器后台线程已停止。")

    async def _check_single_proxy_async(self, proxy_url: str, semaphore: asyncio.Semaphore) -> str | None:
        """异步验证单个代理"""
        async with semaphore:
            try:
                st1 = time.time()
                async with httpx.AsyncClient(
                    proxy=proxy_url,
                    timeout=httpx.Timeout(
                        connect=3,
                        read=3,
                        write=3,
                        timeout=self.timeout * 2
                    ),
                    follow_redirects=True
                ) as client:
                    response = await client.get(self.test_url)
                    #logger.info(f"{proxy_url}: {time.time()-st1:.2f}s")
                    
                    if response.status_code == 404 or (response.status_code == 200 and "origin" in response.text):
                        return proxy_url
            except Exception:
                pass
            return None

    async def _refresh_proxies_async(self, max_workers: int = 50) -> list:
        if not self.raw_proxies:
            logger.warning("待验证代理池为空")
            return []
        
        logger.info(f"开始验证 {self.max_valid_proxy}/{len(self.raw_proxies)} 个代理...")
        
        semaphore = asyncio.Semaphore(max_workers)
        
        tasks = [
            asyncio.create_task(self._check_single_proxy_async(proxy, semaphore))
            for proxy in self.raw_proxies
        ]
        
        temp_valid = []
        valid_count = 0
        completed = 0
        
        for coro in asyncio.as_completed(tasks):
            completed += 1
            try:
                result = await coro
                if result:
                    temp_valid.append(result)
                    valid_count += 1
                    logger.debug(f"[+] 代理验证成功: {result}")
            except asyncio.CancelledError:
                continue
            except Exception as e:
                logger.warning(f"验证异常: {e}")
            
            if completed % 100 == 0:
                logger.info(f"已验证：{valid_count}/{completed}")
            
            if valid_count >= self.max_valid_proxy:
                logger.info(f"达到最大有效值 {valid_count}，退出验证")
                # ✅ 现在 tasks 中的元素是 Task，有 done() 方法
                for task in tasks:
                    if not task.done():
                        task.cancel()
                break
        
        logger.info(f"验证完成。有效代理: {valid_count}/{completed}")
        return temp_valid

    def refresh_proxies(self, max_workers: int = 50):
        """同步入口函数"""
        temp_valid = asyncio.run(self._refresh_proxies_async(max_workers))
        
        with self._lock:
            self.valid_proxies = temp_valid
            if temp_valid:
                with open(f"{self.file_path}-valid.txt", "w", encoding="utf-8") as f:
                    for proxy in temp_valid:
                        f.write(f"{proxy}\n")
            logger.info(f"当前可用代理总数: {len(self.valid_proxies)}/{len(self.raw_proxies)}")
            
            
# ----------------- 自定义自动路由代理传输层 -----------------
class DynamicProxyTransport(httpx.BaseTransport):
    """
    【高性能并发优化版】
    既解决了 WinError 10038 的 Socket 过早释放问题，
    又解除了多线程排队锁，真正实现多线程高并发互不干扰。
    """
    def __init__(self, proxy_manager: ProxyManager, *args, **kwargs):
        super().__init__()
        self.proxy_manager = proxy_manager

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # 1. 检查当前请求（或重定向子请求）的 extensions 中是否已经绑定过代理
        bound_proxy = request.extensions.get("bound_proxy_url", None)

        if bound_proxy is not None:
            # 属于重定向请求，继续沿用上一次的代理
            proxy_url = bound_proxy
            # logger.debug(f"[Redirect] 重定向请求，沿用原代理: {proxy_url}")
        else:
            # 属于全新发起的请求，从代理池随机抽取新代理
            proxy_url = self.proxy_manager.get_random_proxy()
            # 将选中的代理绑定到 extensions 中，以便后续重定向能够继承
            request.extensions["bound_proxy_url"] = proxy_url
        
        # 1. 根据是否有代理，无锁、独立地为当前线程创建独享的底层 Transport
        if not proxy_url:
            logger.warning("无可用代理，将使用本地直接连接。")
            sub_transport = httpx.HTTPTransport()
        else:
            logger.info(f"[Route] {request.method} {request.url} -> 代理: {proxy_url}")
            # 独立创建，绝不共享同一个 Transport 实例，彻底消除底层连接池的排队锁
            sub_transport = httpx.HTTPTransport(proxy=proxy_url)
        
        try:
            # 2. 执行请求（这里千万不能写 inside 'with sub_transport:'）
            response = sub_transport.handle_request(request)
            
            # 3. 【核心黑魔法】：将 sub_transport 的 close 方法注入到 response 的扩展中
            # 当外层 Client 或业务代码读取完数据并调用 response.close() 时，
            # 会连带触发这个 sub_transport.close()，从而完美保证 Socket 生命周期完整，绝不报 10038 错误。
            original_close = response.close
            def chained_close():
                original_close()      # 先关闭响应流
                sub_transport.close() # 再安全地关闭这个独立的 Transport
            
            response.close = chained_close
            return response

        except Exception as e:
            # 如果在请求期间就挂了，立刻手动释放连接，防止内存和句柄泄漏
            sub_transport.close()
            raise e

    def close(self):
        # 此时所有单次请求的子传输层都由响应对象负责销毁，基类直接清空即可
        pass
        
class DynamicProxyTransport2(httpx.HTTPTransport):
    """
    自定义代理路由层：每个请求发起的瞬间，去 ProxyManager 实时申请一个随机可用代理。
    """
    def __init__(self, proxy_manager: ProxyManager, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.proxy_manager = proxy_manager

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        proxy_url = self.proxy_manager.get_random_proxy()
        if not proxy_url:
            logger.warning("无可用代理，将使用本地直接连接。")
            return super().handle_request(request)
        
        # 使用 httpx.HTTPTransport 实例化代理传输
        with httpx.HTTPTransport(proxy=proxy_url) as proxy_transport:
            # 【修复点】：request.url.method 修改为 request.method
            logger.info(f"[Route] {request.method} {request.url} -> 代理: {proxy_url}")
            return proxy_transport.handle_request(request)


class DynamicProxyAsyncTransport(httpx.AsyncBaseTransport):
    """
    【高性能异步并发优化版】
    1. 继承 AsyncBaseTransport，完美适配 httpx.AsyncClient
    2. 解决 WinError 10038 Socket 过早释放问题
    3. 【核心优化】按 proxy_url 缓存 Transport 实例，实现真正的 Keep-Alive 连接复用，
       避免每次请求新建 Transport 导致的端口耗尽和性能断崖式下跌。
    """
    
    def __init__(self, proxy_manager, *args, **kwargs):
        super().__init__()
        self._cache_lock = asyncio.Lock()
        self.proxy_manager = proxy_manager
        # 【性能核心】缓存已创建的 Transport，key 为 proxy_url
        self._transport_cache: Dict[Optional[str], httpx.AsyncHTTPTransport] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # 1. 检查当前请求（或重定向子请求）的 extensions 中是否已经绑定过代理
        bound_proxy = request.extensions.get("bound_proxy_url", None)

        if bound_proxy is not None:
            proxy_url = bound_proxy
        else:
            proxy_url = self.proxy_manager.get_random_proxy()
            request.extensions["bound_proxy_url"] = proxy_url
        
        # 2. 【性能优化】从缓存中获取或创建专属的 AsyncHTTPTransport
        # 这样既保证了不同代理之间连接池隔离，又实现了相同代理的 TCP 连接复用 (Keep-Alive)
        async with self._cache_lock:
            if proxy_url not in self._transport_cache:
                if not proxy_url:
                    logger.warning("无可用代理，将使用本地直接连接。")
                    self._transport_cache[proxy_url] = httpx.AsyncHTTPTransport()
                else:
                    logger.info(f"[Route] {request.method} {request.url} -> 代理: {proxy_url}")
                    self._transport_cache[proxy_url] = httpx.AsyncHTTPTransport(proxy=proxy_url)
            
            sub_transport = self._transport_cache[proxy_url]
        
        try:
            # 3. 异步执行请求
            response = await sub_transport.handle_async_request(request)
            
            # 4. 【核心黑魔法异步版】：拦截 response.aclose，确保 sub_transport 的生命周期管理
            # 注意：异步环境下必须拦截 aclose 而不是 close
            original_aclose = response.aclose
            
            async def chained_aclose():
                await original_aclose()      # 先关闭响应流
                # 注意：这里我们不调用 sub_transport.aclose()！
                # 因为 sub_transport 被缓存了，如果在这里关闭，下次复用就会报错。
                # 它的生命周期应该由外层 AsyncClient 或程序退出时统一管理。
            
            response.aclose = chained_aclose
            return response

        except Exception as e:
            # 如果请求期间失败，记录日志并向上抛出
            # 同样，不要关闭缓存的 sub_transport，让它保持活跃以供后续重试或请求使用
            logger.error(f"请求失败: {e}")
            raise e

    async def aclose(self):
        """
        当外层 AsyncClient 关闭时，统一清理所有缓存的 Transport，释放底层 Socket。
        """
         # 【关键修复】在锁内提取列表并清空字典，防止遍历期间被修改
        async with self._cache_lock:
            # 转换为 list 副本，即使后续有极小概率的并发访问也不会影响当前遍历
            transports_to_close = list(self._transport_cache.values())
            self._transport_cache.clear()
        
        # 【性能关键】在锁外执行耗时的 aclose 操作，避免阻塞事件循环
        for transport in transports_to_close:
            await transport.aclose()
            
        await super().aclose()
        
# ----------------- 高并发 HTTP 请求封装函数 -----------------

def concurrent_requests(
    url: str,
    method: str = "GET",
    headers: Dict[str, str] = None,
    # list_of_params 对应每个请求的可变参数。
    # 数组长度代表需要请求的总次数，列表里的每一个元素（如dict）会传给 requests 的 params 或 json/data。
    variable_params: List[Dict[str, Any]] = None,
    param_type: str = "params",  # "params" (URL参数), "json" (JSON payload), 或 "data" (Form表单)
    concurrency: int = 10,
    proxy_manager: ProxyManager = None,
    timeout: float = 10.0
) -> List[Tuple[Dict[str, Any], httpx.Response | Exception]]:
    """
    多线程高并发请求函数：
    1. 自动利用有效代理池分流。
    2. 支持并发 get/post 以及不同的可变参数。
    3. 返回一个元组列表：[(所用可变参数, 对应的 Response 对象 或 Exception 异常对象), ...]
    """
    method = method.upper()
    headers = headers or {}
    variable_params = variable_params or [{}]  # 如果未传参数，则默认发起 1 个无参请求
    results = [None] * len(variable_params)   # 预分配，保持返回顺序与传入参数顺序一致

    # 如果传入了代理管理器，则使用动态代理传输层；否则直连
    transport = DynamicProxyTransport(proxy_manager) if proxy_manager else None

    def worker(index: int, var_param: Dict[str, Any]):
        kwargs = {"headers": headers, "timeout": timeout}
        
        # 根据 param_type 设置传输参数
        if method == "GET":
            # GET 请求通常只用 params
            kwargs["params"] = var_param
        else:
            # POST 等请求可以支持 json 或者是 form data
            if param_type == "json":
                kwargs["json"] = var_param
            elif param_type == "data":
                kwargs["data"] = var_param
            else:
                kwargs["params"] = var_param

        try:
            with httpx.Client(transport=transport) as client:
                response = client.request(method, url, **kwargs)
                return index, var_param, response
        except Exception as e:
            logger.error(f"请求失败 [索引 {index}]: {e}")
            return index, var_param, e

    logger.info(f"[*] 开始高并发网络请求。总请求数: {len(variable_params)}，并发数 (max_workers): {concurrency}")
    
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [
            executor.submit(worker, idx, param) 
            for idx, param in enumerate(variable_params)
        ]
        for future in as_completed(futures):
            idx, param, outcome = future.result()
            results[idx] = (param, outcome)

    logger.info("[*] 所有并发请求执行完毕。")
    return results


# ----------------- 完整运行演示 -----------------

if __name__ == "__main__":
    # 1. 创建临时的本地代理文本文件
    proxy_filename = ".logs/http.txt"
    '''
    with open(proxy_filename, "w", encoding="utf-8") as f:
        f.write("# 代理列表。可随时手动在文件中增加或修改，后台会自动更新加载。\n")
        # 预设几个公开测试 IP，实际使用请替换为您自己的有效代理列表
        f.write("http://8.219.97.188:80\n")
        f.write("http://47.251.43.115:80\n")
        f.write("http://127.0.0.1:9999\n") # 模拟失效代理
    '''
    # 2. 初始化代理管理器，并启动后台自动定时验证（这里设为 60 秒检查一次文件和有效性）
    pm = ProxyManager(file_path=proxy_filename, test_url='https://vip.stock.finance.sina.com.cn',max_valid_proxy=30,  check_interval=90, timeout=5.0)
    logger.info(f"有效代理：{pm.get_valid_proxy_count()}")
    time.sleep(30)
    #txt = pm.load_proxies_from_url()
    #print(txt)
    import sys
    sys.exit()
    '''
    # 3. 构造 5 个请求的可变参数（例如：页码，或者查询ID）
    # 如果是 POST 请求，这些可以是传给 Body 的不同 JSON 内容
    my_tasks = [
        {"page": 1, "keyword": "python"},
        {"page": 2, "keyword": "httpx"},
        {"page": 3, "keyword": "multithreading"},
        {"page": 4, "keyword": "proxy"},
        {"page": 5, "keyword": "concurrency"},
    ]
    
    # 4. 调用封装的多线程高并发请求函数并发抓取
    # 示例演示并发执行 GET 请求
    api_url = "https://httpbin.org/get"
    response_list = concurrent_requests(
        url=api_url,
        method="GET",
        variable_params=my_tasks,
        concurrency=3,            # 并发限制数
        proxy_manager=pm,         # 传入代理管理器自动切换代理
        timeout=5.0
    )

    # 5. 输出结果
    print("\n" + "="*30 + " 执行结果汇总 " + "="*30)
    for param, res in response_list:
        if isinstance(res, httpx.Response):
            print(f"成功 -> 参数: {param} | 响应状态码: {res.status_code} | 返回数据长度: {len(res.text)}")
        else:
            print(f"失败 -> 参数: {param} | 异常信息: {res}")
    '''
    # 优雅退出后台定时轮询线程
    pm.stop()
