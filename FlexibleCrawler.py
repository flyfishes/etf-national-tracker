import re
import queue
import logging
import threading
import time
from typing import List, Dict, Any, Callable, Tuple
from types import SimpleNamespace
import httpx
import asyncio
from concurrent.futures import ThreadPoolExecutor,as_completed
from datetime import datetime
from proxy_manager import DynamicProxyAsyncTransport,ProxyManager
from urllib.parse import urlparse, parse_qsl, urlunparse
from utils.trace_error import traceError
from fetcher import BaseFetcher,FetchError

logger = logging.getLogger("FlexibleCrawler")

class FlexibleCrawler(BaseFetcher):
    def __init__(self, proxy_manager=None, concurrency: int = 10, timeout: float = 10.0, max_retries: int = 3):
        self.proxy_manager = proxy_manager
        self.concurrency = concurrency
        self.timeout = timeout
        self.max_retries = max_retries  # 最大重试次数
        self.transport = DynamicProxyAsyncTransport(proxy_manager) if proxy_manager else None
        self.max_error = 5

    def fetch(self, url: str, method: str = "GET", headers: dict = None, body: dict = None, extra: dict = None) -> dict|list:
        if not extra:
            text = f"FlexibleCrawler fetch Warning: extra is None, url: {url}"
            logger.warning(text)
            return {
                    "status_code": 599,
                    "text": text,
                    "param": {},
                    "headers": None,
                    "elapsed": 0,
                }
        start_time = time.time()
        initial_param = extra.get("initial_param", {})
        max_num_page = extra.get("max_num_page", 100)
        parse_total_pages_fn = extra.get("parse_total_pages_fn", None)
        next_param_generator = extra.get("next_param_generator", None)
        is_empty_response_fn = extra.get("is_empty_response_fn", None)
        results_case = self.crawl_dynamic_tasks(
                url=url,
                method=method,
                headers=headers,
                max_num_page=max_num_page,
                initial_param=initial_param,
                parse_total_pages_fn=parse_total_pages_fn,
                next_param_generator=next_param_generator,  # 告诉引擎怎么翻页
                is_empty_response_fn=is_empty_response_fn # 告诉引擎什么时候停下来
            )

        results = []
        for param, res in results_case:
            if isinstance(res, httpx.Response):
                results.append({
                    "param": param,
                    "status_code": res.status_code,
                    "text": res.text ,
                    "headers": dict(res.headers),
                    "elapsed": time.time() - start_time
                })
            else:
                results.append({
                    "param": param,
                    "status_code": 598,
                    "text": str(res),
                    "headers": None,
                    "elapsed": time.time() - start_time
                })

        return results

    def _sanitize_url_and_params(self, url: str, dynamic_param: dict) -> tuple[str, dict]:
        """
        将 url 字符串 ? 后面的参数自动转成 dict，并与 dynamic_param 合并。
        返回: (干净的无参数url, 合并后的完整params字典)
        """
        parsed_url = urlparse(url)
        
        # 1. 提取 URL 原本自带的 query 参数并转为字典
        url_params = dict(parse_qsl(parsed_url.query, keep_blank_values=True))
        
        # 2. 与动态参数（如当前的 page）进行合并，动态参数会覆盖 URL 原有的同名参数
        combined_params = {**url_params, **dynamic_param}
        
        # 3. 重新组装一个彻底去掉 ? 后面内容的干净 URL
        # _replace(query="") 会清空原本的 query 字符串
        clean_url = urlunparse(parsed_url._replace(query=""))
        
        return clean_url, combined_params
        

    async def _execute_single_request_async(self, client: httpx.AsyncClient, method: str, url: str, 
                                 param: Dict[str, Any], param_type: str, headers: Dict[str, str]) -> httpx.Response:
        """
        【健壮性升级】执行单次请求，若遭遇网络、超时或代理失效，自动进行 n 次重试。
        """
        kwargs = {"headers": headers, "timeout": self.timeout}
        if method.upper() == "GET":
            target_url ,finalparam = self._sanitize_url_and_params(url,param)
            kwargs["params"] = finalparam
        else:
            target_url = url        
            if param_type == "json":
                kwargs["json"] = param
            elif param_type == "data":
                kwargs["data"] = param
            else:
                kwargs["params"] = param
        
        # --- 开始带重试的请求循环 ---
        # 允许请求的总次数 = 1次初试 + max_retries次重试
        total_attempts = 1 + self.max_retries
        
        for attempt in range(1, total_attempts + 1):
            try:
                # 调用底层 client 发起请求
                # 注意：如果是第二次及以上的重试，底层 DynamicProxyTransport 在被触发时
                # 会自动重新执行随机抽样，为本次重试换一个新代理，实现自动故障转移！
                response = await client.request(method.upper(), target_url, follow_redirects=True, **kwargs)
                
                # 如果是业务级的特定错误码（如 502/503/407代理认证失败），也可以视作代理失效主动触发重试
                if response.status_code in [407, 502, 503, 504] and attempt < total_attempts:
                    logger.warning(f"[Retry] 遇到错误状态码 {response.status_code}，参数 {param} 准备进行第 {attempt}/{self.max_retries} 次重试...")
                    continue
                response.read() # 强制驱动底层 Socket 接收完全部流式数据。
                return response  # 请求成功，直接返回结果
                
            except (httpx.ConnectError, httpx.TimeoutException, httpx.ProxyError, httpx.ReadError, httpx.ProtocolError, httpx.RemoteProtocolError) as e:
                # 捕获所有常见的物理网络/超时/代理异常
                if attempt < total_attempts:
                    logger.warning(f"[Retry] 请求异常 ({type(e).__name__})，参数 {param} 正在尝试第 {attempt}/{self.max_retries} 次自动切换代理重试...")
                else:
                    logger.error(f"[Fail] 参数 {param} 已达到最大重试次数 {self.max_retries}，最终宣告失败。")
                    raise e  # 达到重试上限，抛出异常交由外层调度登记
                 
    async def fetch_static_pages_async(self,
        parse_total_pages_fn, is_empty_response_fn, 
        future_tasks:dict,page_key:str,pages_key:str,data_key:str, method:str,url:str,max_num_page:int, initial_param:str, param_type:str, headers:dict)-> List[Tuple[Dict[str, Any], Any]]:
        """抓取固定页码总数的内容"""
        results = []
        
        # 【性能优化关键】: 复用单个 AsyncClient，并通过 Limits 严格控制并发连接数
        # 这比在每个线程/任务中创建新 Client 性能高得多，且能复用 TCP 连接 (Keep-Alive)
        limits = httpx.Limits(
            max_connections=self.concurrency,
            max_keepalive_connections=self.concurrency
        )
        async with httpx.AsyncClient( transport=self.transport, timeout=10.0, limits=limits) as client:
            if future_tasks:
                logger.info(f"[Crawler] 模式O：重试任务：{[task[page_key] for task in future_tasks]}")
            else:
                logger.info("[Crawler] 模式一：解析第一页动态生成全量任务...")
                try:
                    first_resp = await self._execute_single_request_async(client, method, url, initial_param, param_type, headers)
                    results.append((initial_param, first_resp))
                    
                    if first_resp.status_code != 200:
                        logger.error(f"第一页请求失败，状态码: {first_resp.status_code}")
                        return results
                    
                    future_tasks = parse_total_pages_fn(first_resp,data_key=pages_key,page_key=page_key)
                    logger.info(f"[Crawler] 成功解析出后续 1+{len(future_tasks)}/{max_num_page}Max 个任务，开始多线程高并发抓取...")
                    future_tasks = future_tasks[:max_num_page-1]
                except Exception as e:
                    logger.exception(e)
                    logger.error(f"请求或解析第一页失败: {e}")
                    return [(initial_param, e)]
            
            
            # 定义异步 worker
            async def _worker_async(param):
                try:
                    # 调用异步化的重试封装函数
                    resp = await self._execute_single_request_async(
                        client, method, url, param, param_type, headers
                    )
                    return param, resp
                except Exception as ex:
                    #logger.exception(ex)
                    logger.error(f"[_worker_async] 任务失败({type(ex).__name__}), 参数：{param}") 
                    return param, ex

            # 创建所有异步任务
            tasks = [asyncio.create_task(_worker_async(p)) for p in future_tasks]
            
            # 使用 asyncio.as_completed 实现“完成一个处理一个”
            for future in asyncio.as_completed(tasks):
                try:
                    p, outcome = await future
                except asyncio.CancelledError:
                    # 任务被熔断取消，正常跳过
                    continue
                
                results.append((p, outcome))
                
                # 熔断逻辑：仅在正常拿到 Response 对象时进行判空
                if isinstance(outcome, httpx.Response) and is_empty_response_fn:
                    try:
                        if is_empty_response_fn(outcome, data_key=data_key):
                            logger.info(f"返回有效数据内容为空，启动熔断退出剩余任务。参数: {p}")
                            
                            # 【异步优势】: 取消所有尚未完成的任务
                            # 正在 await 网络请求的任务会被中断，立即释放资源
                            for task in tasks:
                                if not task.done():
                                    task.cancel()
                            
                            break
                    except Exception as e:
                        logger.error(f"解析判空函数出错: {e}")
            
            # 【善后处理】: 确保所有被 cancel 的任务都被 await，避免 "Task exception was never retrieved" 警告
            for task in tasks:
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            
            return results

    async def fetch_dynamic_pages_async(self, 
        initial_param, 
        next_param_generator, 
        is_empty_response_fn, 
        max_num_page,
        method, url, param_type, headers
    ):
        """抓取不知道页码总数的内容"""
        results = []
        
        # 1. 异步状态管理
        task_queue = asyncio.Queue()
        stop_signal = asyncio.Event()
        
        # 2. 预填充初始任务队列 (保持与原逻辑一致: concurrency * 2)
        current_p = initial_param
        for _ in range(self.concurrency * 2):
            await task_queue.put(current_p)
            current_p = next_param_generator(current_p)
        
        state = {"next_to_preset": current_p}
        state_lock = asyncio.Lock()
        results_lock = asyncio.Lock()
        
        finish_jobs = 0
        error_jobs = 0

        # 3. 异步 Worker 定义
        async def _worker_dynamic(worker_id: int):
            nonlocal finish_jobs, error_jobs
            
            # 【性能核心】: 所有 worker 共享同一个 AsyncClient，复用底层 TCP 连接池 (Keep-Alive)
            # 配合你之前的 DynamicProxyAsyncTransport，能实现极致的并发性能
            limits = httpx.Limits(max_connections=self.concurrency, max_keepalive_connections=self.concurrency)
            async with httpx.AsyncClient(
                transport=self.transport, 
                timeout=10.0, 
                limits=limits
            ) as client:
                
                while not stop_signal.is_set():
                    try:
                        # 带超时的获取，以便定期检查 stop_signal，避免永久阻塞
                        param = await asyncio.wait_for(task_queue.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue  # 超时后进入下一次循环，重新检查 stop_signal
                    
                    try:
                        # 发起异步的自带重试的内部请求
                        response = await self._execute_single_request_async(
                            client, method, url, param, param_type, headers
                        )
                        finish_jobs += 1
                        
                        # 检查全局终止条件
                        should_stop = 0
                        msg = ""
                        if finish_jobs >= max_num_page:
                            should_stop = 1
                            msg = f"[Termination] 抓取页面数超过最大限制: {finish_jobs}。"
                        elif is_empty_response_fn(response):
                            should_stop = 2
                            msg = f"[Termination] 参数 {param} 返回空数据，激活全局终止信号。"
                        
                        if should_stop!=2:
                            async with results_lock:
                                results.append((param, response))
                        if should_stop>0:
                            logger.info(msg)
                            stop_signal.set()
                            task_queue.task_done()
                            break  # 当前 worker 退出
                        
                        # 正常拿到有效数据，生产后续页面任务
                        async with state_lock:
                            next_p = state["next_to_preset"]
                            task_queue.put_nowait(next_p)
                            state["next_to_preset"] = next_param_generator(next_p)

                    except Exception as ex:
                        # 只有当单页重试了 max_retries 次均告失败后，才会走到这里
                        logger.error(f"请求最终彻底失败 [参数 {param}]: {ex}")
                        async with results_lock:
                            results.append((param, ex))
                        error_jobs += 1
                        
                        if error_jobs >= self.max_error:
                            logger.info(f"超过错误总次数: {self.max_error}")
                            stop_signal.set()
                            task_queue.task_done()
                            break  # 当前 worker 退出
                        
                        # 盲爬时若某页彻底挂了，补发后面一页，防止队列断流 (与原逻辑保持一致)
                        async with state_lock:
                            next_p = state["next_to_preset"]
                            task_queue.put_nowait(next_p)
                            state["next_to_preset"] = next_param_generator(next_p)
                            
                    finally:
                        task_queue.task_done()

        # 4. 启动并发 Worker
        workers = [
            asyncio.create_task(_worker_dynamic(i)) 
            for i in range(self.concurrency)
        ]
        
        # 5. 等待所有 worker 完成
        await asyncio.gather(*workers)
        
        # 6. 清理：取消任何可能仍在挂起的队列获取操作 (防御性编程)
        for w in workers:
            if not w.done():
                w.cancel()
                
        return results
        
    def crawl_dynamic_tasks(
        self,
        url: str,
        method: str = "GET",
        headers: Dict[str, str] = None,
        param_type: str = "params",
        max_num_page: str = 300,
        initial_param: Dict[str, Any] = None,
        next_param_generator: Callable[[Dict[str, Any]], Dict[str, Any]] = None,
        parse_total_pages_fn: Callable[[httpx.Response,str], List[Dict[str, Any]]] = None,
        is_empty_response_fn: Callable[[httpx.Response,str], bool] = None
    ) -> List[Tuple[Dict[str, Any], Any]]:
        
        initial_param = initial_param or {"page": 1}
        results = []
        results_lock = threading.Lock()
        
        #提取initial_param第一个参数为page
        page_key = next(iter(initial_param), 'page')  

        #获取重试的页码
        future_tasks=[]
        if 'retrylist' in initial_param:
            for value in initial_param['retrylist']:
                future_tasks.append({page_key: value})
        if 'dkey' in initial_param:
            data_key = initial_param['dkey']
        else:
            data_key = 'data'
        if 'pkey' in initial_param:
            pages_key = initial_param['pkey']
        else:
            pages_key = data_key

        # ----------------- 情况 1: 解析第一页获取总任务(或者重试指定页码任务)，随后全量并发 -----------------
        if future_tasks or parse_total_pages_fn:
            coro = self.fetch_static_pages_async(parse_total_pages_fn, is_empty_response_fn, future_tasks,page_key,pages_key, data_key, method,url,max_num_page,initial_param, param_type, headers)
            results = asyncio.run(coro)
            return results

        # ----------------- 情况 2: 盲爬直到为空 -----------------
        elif is_empty_response_fn and next_param_generator:
            logger.info("[Crawler] 模式二：盲爬模式。启用预推与容错机制...")
            coro = self.fetch_dynamic_pages_async(initial_param, 
                        next_param_generator, 
                        is_empty_response_fn, 
                        max_num_page,
                        method, url, param_type, headers)
            results = asyncio.run(coro)
            results.sort(key=lambda x: x[0].get("page", 0))
            return results
        else:
            raise ValueError("参数配置错误。")
       
       
    def safe_close(self):
        self.proxy_manager.stop()

    # 1. 编写“判定是否为空”的函数
    def check_if_response_is_empty(self,response: httpx.Response,data_key:str="data") -> bool:
        # 检查 1：如果返回状态码是 404 或 500
        try:
            if response.status_code != 200:
                logger.info(f"状态码错误：{response.status_code}")
                return True
        except Exception:
            logger.warning(f"非response对象：{response}")
            return False
            
        # 2. 检查是否返回了空字符串或空白字符
        text_content = response.text.strip()
        if not text_content or text_content == "null":
            logger.info(f"检测返回空字符")
            return True
            
        # 检查 2：如果是 JSON 格式，检查核心列表是否为空
        try:
            data = response.json()
            # 假设 API 结构为 {"data": []} 或直接返回数组 []
            if isinstance(data, list) and len(data) == 0:
                return True
            if isinstance(data, dict) :
                subdata = data.get(data_key, [])
                if subdata is None or len(subdata)==0:
                    return True
                else:
                    return False 
        except Exception:
            pass
        
        # 检查 3：如果是 HTML 格式，检查是否包含“暂无数据”或文本长度太小
        if "暂无数据" in response.text or len(response.text.strip()) < 20:
            return True
            
        return False


    # 1. 编写“解析后续所有页”的函数eastmoney
    def parse_html_or_json_total_pages(self,first_response: httpx.Response,data_key:str='data', page_key:str='page', page_size:int=None) -> List[Dict[str, Any]]:
        tasks = []
        keylist_total = ['count', 'total','dktotal']
        keylist_pages = [ 'tc','pages','total_pages','pagecount']
        try:
            data = first_response.json()
            if isinstance(data,list):
                data = data[0]
            subdata = data.get(data_key) if data_key else data
            matched_key = None
            total_pages =1
            pagesize=1
            total_count=0
            if subdata and isinstance(subdata,dict):
                for key in keylist_total:
                    if key in subdata:
                        matched_key=key
                        total_count = subdata[key]
                        break
                if matched_key:
                    for item,values in subdata.items():                
                        if isinstance(values,list):
                            pagesize = len(values)
                            total_pages = (total_count+ pagesize - 1)// pagesize
                            break
                else:
                    for key in keylist_pages:
                        if key in subdata:
                            total_pages=subdata[key]
                            break
                
        except Exception:
            # 示例 B：如果是 HTML 格式，用正则匹配总页数
            # 假设网页中含有 "共 10 页" 这样的字样
            match = re.search(r"共\s*(\d+)\s*页", first_response.text)
            total_pages = int(match.group(1)) if match else 1
        
        # 已经拿到了第一页（page=1），我们将后续的 page=2 到 page=total_pages 放入任务列表
        for page in range(2, total_pages + 1):
            tasks.append({page_key: page})
        return tasks
        
    # 2. 编写“如何生成下一页参数”的函数
    def get_next_page_param(self, current_param: Dict[str, Any], page_key:str="page") -> Dict[str, Any]:
        current_page = current_param.get(page_key, 1)
        return {page_key: current_page + 1}

def fetch_data(urls:SimpleNamespace, args:SimpleNamespace):
    # 实例化爬虫引擎
    force_url = args.force_url
    timeout = args.timeout
    concurrency = args.concurrency
    max_num_page = args.max_num_page
    proxy_filename = args.extra.get('proxy_filename','.logs/http.txt')
    test_url = args.extra.get('test_url','https://vip.stock.finance.sina.com.cn')
    max_valid_proxy = args.extra.get('max_valid_proxy',30)
    check_interval = args.extra.get('check_interval',300)
    
    if args.max_valid_proxy>0:
        # 2. 初始化代理管理器，并启动后台自动定时验证（这里设为 60 秒检查一次文件和有效性）
        pm = ProxyManager(file_path=proxy_filename,force_url=force_url, test_url=test_url,max_valid_proxy=max_valid_proxy,check_interval=check_interval, timeout=timeout)
        logger.info(pm.valid_proxies)
        min_valid_proxy = getattr(args, 'min_valid_proxy', 0)
        if min_valid_proxy>0:
            valid_proxy = pm.get_valid_proxy_count()
            if min_valid_proxy>valid_proxy:
                pm.close()
                text = f"当前有效代理数{valid_proxy}小于最低数{min_valid_proxy}，退出"
                logger.warning(text)
                return {
                    "status_code": 580,
                    "text": text,
                    "param": {},
                    "headers": None,
                    "elapsed": 0,
                }
    else:
        pm = None
    
    crawler = FlexibleCrawler(proxy_manager=pm, concurrency=concurrency)

    timestamp = int(datetime.now().timestamp() * 1000)

    #url_id: str
    url = urls.url              
    method = urls.method
    headers = urls.headers
    extra = {
        "body": urls.body,
        "max_num_page": max_num_page,
        "fetch_config": urls.fetch_config,
        "table_config": urls.table_config,
        "initial_param": urls.extra.get('init',{}),
    }
    fn_map = {
        "parse_html_or_json_total_pages": crawler.parse_html_or_json_total_pages,
        "get_next_page_param": crawler.get_next_page_param,
        "check_if_response_is_empty": crawler.check_if_response_is_empty
    }
    
    if 'parse_total_pages_fn' in urls.extra.get('page_fn',{}):
        extra['parse_total_pages_fn'] = fn_map.get(urls.extra['page_fn']['parse_total_pages_fn'],None)
    if "next_param_generator" in urls.extra.get('page_fn',{}):
        extra['next_param_generator'] = fn_map.get(urls.extra['page_fn']['next_param_generator'],None)
    if "is_empty_response_fn" in urls.extra.get('page_fn',{}):
        extra['is_empty_response_fn'] = fn_map.get(urls.extra['page_fn']['is_empty_response_fn'],None)
    
    # 2. 发起请求    
    if args.other:
        initial_param.update({k: v for k, v in args.other.items() if k == 'retrylist'})

    results_case = crawler.fetch(url=url,method=method, headers=headers,extra=extra)

    if pm: pm.stop()
    return results_case

def parse_unknown_args(unknown_args):
    """将未知参数列表转换为字典"""
    result = {}
    i = 0
    while i < len(unknown_args):
        # 获取参数名（去掉开头的 --）
        key = unknown_args[i].lstrip('-')
        
        # 检查是否有对应的值
        if i + 1 < len(unknown_args) and not unknown_args[i + 1].startswith('-'):
            result[key] = unknown_args[i + 1]
            i += 2
        else:
            # 布尔标志，没有值
            result[key] = True
            i += 1
    return result

def unknown_args_to_dict(unknown_args):
    result = {}
    i = 0
    while i < len(unknown_args):
        arg = unknown_args[i]
        
        # 情况 1: 处理 --key=value 或 -k=v 格式
        if '=' in arg and arg.startswith('-'):
            key, value = arg.split('=', 1)
            result[key] = value
            i += 1
            
        # 情况 2: 处理 --key value 或 -k v 格式
        elif arg.startswith('-'):
            key = arg
            # 检查下一个元素是否存在，且不是另一个以 '-' 开头的参数
            if i + 1 < len(unknown_args) and not unknown_args[i+1].startswith('-'):
                result[key] = unknown_args[i+1]
                i += 2
            else:
                # 这是一个没有值的布尔标志 (flag)，例如 --verbose
                result[key] = True
                i += 1
                
        # 情况 3: 孤立的值（没有对应的 key），可以选择忽略或特殊处理
        else:
            i += 1 
            
    return result    
       
if __name__ == "__main__":
    #import sys
    import argparse,ast
    parser = argparse.ArgumentParser()
    parser.add_argument("-r", "--cmd", type=str, default='')
    parser.add_argument("-f", "--force_url", type=bool, default=False, help='强制从proxy url获取')
    parser.add_argument("-i", "--check_interval", type=int, default=300)
    parser.add_argument("-p", "--max_num_page", type=int, default=10)    
    parser.add_argument("-v", "--max_valid_proxy", type=int, default=30)
    parser.add_argument("-e", "--end_date", type=str)
    parser.add_argument("-q", "--quoteday", type=str)
    parser.add_argument('--other', type=ast.literal_eval, help='JSON 格式的字典，例如: {"a": 3, "b": 4}')
    
    args,extra = parser.parse_known_args()
    max_valid_proxy = args.max_valid_proxy
    force_url = args.force_url
    if args.other:[print(f"{key}:{value}") for key,value in args.other.items()]

    # 实例化爬虫引擎
    proxy_filename = ".logs/http.txt"
    # 2. 初始化代理管理器，并启动后台自动定时验证（这里设为 60 秒检查一次文件和有效性）
    if args.max_valid_proxy>0:
        pm = ProxyManager(file_path=proxy_filename,force_url=force_url, test_url="https://vip.stock.finance.sina.com.cn",max_valid_proxy=max_valid_proxy,check_interval=300, timeout=4.0)
        print(pm.valid_proxies);
    else:
        pm = None

    crawler = FlexibleCrawler(proxy_manager=pm, concurrency=10)

    timestamp = int(datetime.now().timestamp() * 1000)
    headers = {"referer":"https://quote.eastmoney.com/center/gridlist.html#concept_board","User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    
    url=f"https://push2.eastmoney.com/weblogin/api/qt/clist/get?np=1&fltt=1&invt=2&cb=&fs=m%3A90%2Bt%3A3%2Bf%3A!50&fields=f12%2Cf13%2Cf14%2Cf1%2Cf2%2Cf4%2Cf3%2Cf152%2Cf20%2Cf8%2Cf104%2Cf105%2Cf128%2Cf140%2Cf141%2Cf207%2Cf208%2Cf209%2Cf136%2Cf222&fid=f3&pz=50&po=1&dect=1&ut=fa5fd1943c7b386f172d6893dbfba10b&wbp2u=6050097634381582%7C0%7C1%7C0%7Cweb&_={timestamp}"
    url=f"https://push2.eastmoney.com/weblogin/api/qt/clist/get?np=1&fltt=1&invt=2&cb=&fs=m%3A0%2Bt%3A6%2Bf%3A!2%2Cm%3A0%2Bt%3A80%2Bf%3A!2%2Cm%3A1%2Bt%3A2%2Bf%3A!2%2Cm%3A1%2Bt%3A23%2Bf%3A!2%2Cm%3A0%2Bt%3A81%2Bs%3A262144%2Bf%3A!2&fields=f12%2Cf13%2Cf14%2Cf1%2Cf2%2Cf4%2Cf3%2Cf152%2Cf5%2Cf6%2Cf7%2Cf15%2Cf18%2Cf16%2Cf17%2Cf10%2Cf8%2Cf9%2Cf23&fid=f3&pn=1&pz=100&po=1&dect=1&ut=fa5fd1943c7b386f172d6893dbfba10b&wbp2u=6050097634381582%7C0%7C1%7C0%7Cweb&_={timestamp}"
    initial_param={"pn":1}#
    # 2. 发起请求
    
    if args.cmd == "em":
        import EmGetdata as em
        data_parm = vars(args)
        data_parm['max_retrieve_page']=args.max_num_page
        data_parm.update(parse_unknown_args(extra))
        print(data_parm)
        EmData= em.EmGetdata(Slevel="INFO")
        EmData.set_crawler(crawler)
        initial_param={"PAGENO":1,"pkey":"metadata"}
        df=EmData.get_data2("ETF份额变动深市", url,initial_param=initial_param, data_parm=data_parm)
        #df=EmData.get_data2("板块个股今日行情", url,initial_param=initial_param, data_parm=data_parm)
        
        print(df.reset_index(drop=True))
    else:
        if args.other:
            initial_param.update({k: v for k, v in args.other.items() if k == 'retrylist'})
        if args.cmd == "emp":
            '''results_case = crawler.crawl_dynamic_tasks(
                url=url,
                method="GET",
                headers=headers,
                max_num_page=args.max_num_page,
                initial_param=initial_param,
                parse_total_pages_fn=crawler.parse_html_or_json_total_pages ,
                is_empty_response_fn=crawler.check_if_response_is_empty
            )'''
            extra = {"initial_param":initial_param,"max_num_page":args.max_num_page, "parse_total_pages_fn":crawler.parse_html_or_json_total_pages,"is_empty_response_fn":crawler.check_if_response_is_empty}
        
        else:
            headers = {"referer":"https://vip.stock.finance.sina.com.cn","User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            url="https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?num=80&sort=symbol&asc=0&node=hs_a&_s_r_a=init"
            initial_param={"page":1}
        
            # 3. 发起请求
            '''
            results_case = crawler.crawl_dynamic_tasks(
                url=url,
                method="GET",
                headers=headers,
                max_num_page=args.max_num_page,
                initial_param=initial_param,
                next_param_generator=crawler.get_next_page_param,  # 告诉引擎怎么翻页
                is_empty_response_fn=crawler.check_if_response_is_empty # 告诉引擎什么时候停下来
            )'''
            extra = {"initial_param":initial_param,"max_num_page":args.max_num_page, "next_param_generator":crawler.get_next_page_param,"is_empty_response_fn":crawler.check_if_response_is_empty}
        results_case = crawler.fetch(url=url,headers=headers,extra=extra)

        # 6. 处理返回的结果集
        print(f"\n爬取任务结束，共计成功抓取了 {len(results_case)} 页数据。")
        failed_num = 0
        for item in results_case:
            param=item['param']
            #if isinstance(res, httpx.Response):
            if item['status_code'] == 200:
                print(f"页码: {param} -> 请求成功，状态码: {item['status_code']}\n {item['text'][:300]}")
            else:
                print(f"页码: {param} -> 请求发生异常: {item['status_code']}\n{item['text']}")
                failed_num+=1
        print(f"失败任务数：{failed_num}")
    
    if pm: pm.stop()
    