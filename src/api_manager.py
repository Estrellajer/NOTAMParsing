import time
import json
import uuid
from typing import Dict, Any, Optional, List, Callable
from openai import OpenAI
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
from dataclasses import dataclass
from enum import Enum
from src.utils import get_logger
from src.utils import extract_json_from_text

# Use a new logger
logger = get_logger('api_manager')

class TaskStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"

@dataclass
class APITask:
    """API call task"""
    id: str
    prompt: str
    input_text: str
    status: TaskStatus = TaskStatus.PENDING
    result: Optional[Dict] = None
    error: Optional[str] = None
    max_retries: int = 3

class APIClient:
    """Simplified API client"""
    
    def __init__(self, 
                 api_key: str,
                 base_url: str = "https://api.openai.com/v1",
                 model: str = "gpt-3.5-turbo",
                 timeout: int = 30,
                 max_tokens: int = 8192,
                 temperature: float = 0,
                 response_format: Optional[Dict[str, str]] = None,
                 extra_body: Optional[Dict[str, Any]] = None):  # Add extra_body parameter
        self.client = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout)
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.response_format = response_format or {}
        self.extra_body = extra_body or {}  # Store extra_body parameter
        self.logger = get_logger('APIClient')
    
    def call_api(self, prompt: str, input_text: str) -> Dict[str, Any]:
        """Single API call (optimized)"""

        self.logger.debug(f"Preparing to call API: model={self.model}, max_tokens={self.max_tokens}")
        self.logger.debug(f"Input text length: {len(input_text)}")

        try:
            messages = [
                {"role": "system", "content": prompt},
                {"role": "user", "content": input_text}
            ]
            
            params = {
                "model": self.model,
                "messages": messages,
                "max_tokens": self.max_tokens,
                "temperature": self.temperature
            }
            
            if self.response_format:
                params["response_format"] = self.response_format
            
            # Key modification: Add extra_body parameter to the actual API call
            if self.extra_body:
                params["extra_body"] = self.extra_body
                self.logger.debug(f"Using extra_body parameter: {self.extra_body}")
            
            response = self.client.chat.completions.create(**params)
            content = response.choices[0].message.content
            
            data_to_return = content
            
            # Parse JSON only if required
            if self.response_format.get('type') == 'json_object':
                try:
                    data_to_return = json.loads(content)
                    self.logger.debug("JSON response parsed successfully")
                except json.JSONDecodeError as e:
                    self.logger.warning(f"Direct JSON parsing failed, attempting extract_json_from_text: {e}")

                    extracted_json = extract_json_from_text(content)
                    if extracted_json is not None:
                        data_to_return = extracted_json
                        self.logger.debug("Successfully parsed using extract_json_from_text")
                    else:
                        self.logger.error("All JSON parsing methods failed")
                        return {
                            'success': False,
                            'error': f'JSON parsing failed: {e}',
                            'raw_response': content
                        }

            # Unified success return structure
            result = {
                'success': True,
                'data': data_to_return,
                'raw_response': content,
                'usage': response.usage.dict() if response.usage else None
            }
            
            self.logger.debug(f"API call succeeded, token usage: {result['usage']}")
            return result
            
        except Exception as e:
            self.logger.error(f"API call failed: {e}")
            return {
                'success': False,
                'error': str(e),
                'raw_response': None
            }

class APIManager:
    """API Manager - Concurrent calls and error handling"""
    
    def __init__(self, 
                 max_workers: int = 5,
                 max_retries: int = 3,
                 retry_delay: float = 1.0,
                 rate_limit: Optional[float] = None):
        self.max_workers = max_workers
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.rate_limit = rate_limit
        
        self.clients: Dict[str, APIClient] = {}
        self.default_client: Optional[APIClient] = None
        
        self.stats = {
            'total_requests': 0,
            'successful_requests': 0,
            'failed_requests': 0,
            'retry_requests': 0,
            'total_tokens': 0
        }
        
        self._last_request_time = 0
        self._lock = threading.Lock()
        self.logger = get_logger('APIManager')
        
        self.logger.debug(f"Initializing APIManager: max_workers={max_workers}, max_retries={max_retries}")
    
    def register_client(self, name: str, client: APIClient, is_default: bool = False):
        """Register a client"""
        self.clients[name] = client
        if is_default or not self.default_client:
            self.default_client = client
        self.logger.info(f"Registered API client: {name} (default: {is_default})")
    
    def setup_clients(self, config: Dict[str, Any]):
        """Set up clients from configuration"""
        self.logger.info(f"Starting to set up API clients, number of configurations: {len(config)}")
        
        for provider, provider_config in config.items():
            if not provider_config.get('api_key'):
                self.logger.warning(f"Skipping {provider}: Missing API key")
                continue
            
            try:
                # Handle provider-specific defaults here
                if provider == 'deepseek':
                    use_json = provider_config.get('use_json_format', True)
                    response_format = {'type': 'json_object'} if use_json else {}
                    
                    client = APIClient(
                        api_key=provider_config['api_key'],
                        base_url="https://api.deepseek.com",
                        model="deepseek-chat",
                        response_format=response_format,
                        **{k: v for k, v in provider_config.items() if k not in ['api_key', 'use_json_format']}
                    )
                elif provider == 'openai':
                    client = APIClient(
                        api_key=provider_config['api_key'],
                        base_url="https://api.openai.com/v1",
                        **{k: v for k, v in provider_config.items() if k != 'api_key'}
                    )
                elif provider == 'qdd':
                    use_json = provider_config.get('use_json_format', True)
                    response_format = {'type': 'json_schema'} if use_json else {}
                    
                    client = APIClient(
                        api_key=provider_config['api_key'],
                        base_url=provider_config.get('base_url', "https://api2.aigcbest.top/v1"),
                        model=provider_config.get('model', "@cf/meta/llama-3.1-8b-instruct"),
                        response_format=response_format,
                        **{k: v for k, v in provider_config.items() if k not in ['api_key', 'use_json_format', 'base_url', 'model']}
                    )
                else:
                    client = APIClient(**provider_config)
                
                self.register_client(provider, client, is_default=(provider == 'deepseek'))
                self.logger.info(f"✅ Successfully set up {provider} client")
                
            except Exception as e:
                self.logger.error(f"❌ Failed to set up {provider} client: {e}")
    
    def single_call(self, 
                    prompt: str, 
                    input_text: str,
                    client_name: Optional[str] = None) -> Dict[str, Any]:
        """Single API call"""
        client = self._get_client(client_name)
        if not client:
            self.logger.error("No available API client")
            return {'success': False, 'error': 'No available client'}
        
        self.stats['total_requests'] += 1
        self.logger.debug(f"Executing single API call, using client: {client_name or 'default'}")
        
        result = self._call_with_retry(client, prompt, input_text)
        
        if result.get('success'):
            self.stats['successful_requests'] += 1
            if result.get('usage'):
                self.stats['total_tokens'] += result['usage'].get('total_tokens', 0)
            self.logger.debug("Single API call succeeded")
        else:
            self.stats['failed_requests'] += 1
            self.logger.warning(f"Single API call failed: {result.get('error')}")
        
        return result
    
    def batch_call(self, 
                   requests: List[Dict[str, Any]],
                   progress_callback: Optional[Callable] = None,
                   client_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """Batch API calls"""
        if not requests:
            self.logger.warning("Batch call requests are empty")
            return []
        
        self.logger.info(f"Starting batch API calls, number of tasks: {len(requests)}")
        
        tasks = [
            APITask(
                id=str(uuid.uuid4()), # Use UUID to ensure uniqueness
                prompt=req['prompt'],
                input_text=req['input_text'],
                max_retries=req.get('max_retries', self.max_retries)
            ) for req in requests
        ]
        
        results = self._execute_batch_parallel(tasks, progress_callback, client_name)
        
        # Summarize batch call results
        success_count = sum(1 for r in results if r['result'].get('success'))
        self.logger.info(f"Batch API calls completed: {success_count}/{len(results)} succeeded")
        
        return results
    
    def _execute_batch_parallel(self, 
                              tasks: List[APITask],
                              progress_callback: Optional[Callable],
                              client_name: Optional[str]) -> List[Dict[str, Any]]:
        """Execute batch tasks concurrently"""
        results = [None] * len(tasks)
        self.logger.debug(f"Using {self.max_workers} threads to execute tasks concurrently")
        
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            future_to_index = {
                executor.submit(self._execute_task, task, client_name): i
                for i, task in enumerate(tasks)
            }
            
            completed_count = 0
            total_tasks = len(tasks)

            for future in as_completed(future_to_index):
                index = future_to_index[future]
                task = tasks[index]
                
                try:
                    result = future.result()
                    results[index] = {'task_id': task.id, 'index': index, 'result': result}
                except Exception as e:
                    self.logger.error(f"Task execution exception: {task.id}: {e}")
                    results[index] = {
                        'task_id': task.id, 
                        'index': index, 
                        'result': {'success': False, 'error': str(e)}
                    }
                finally:
                    completed_count += 1
                    if progress_callback:
                        progress_callback(completed_count, total_tasks)
                    
                    # Log progress every 10 tasks or when all tasks are completed
                    if completed_count % 10 == 0 or completed_count == total_tasks:
                        self.logger.debug(f"Batch task progress: {completed_count}/{total_tasks}")
        
        return results
    
    def _execute_task(self, task: APITask, client_name: Optional[str]) -> Dict[str, Any]:
        """Execute a single task (with retries)"""
        task.status = TaskStatus.RUNNING
        client = self._get_client(client_name)
        
        if not client:
            task.status = TaskStatus.FAILED
            task.error = 'No available client'
            self.logger.error(f"Task {task.id} failed: No available client")
            return {'success': False, 'error': task.error}
        
        self.stats['total_requests'] += 1
        result = self._call_with_retry(client, task.prompt, task.input_text, task.max_retries)
        
        task.status = TaskStatus.SUCCESS if result.get('success') else TaskStatus.FAILED
        task.result = result
        if not result.get('success'):
            task.error = result.get('error')
            self.logger.debug(f"Task {task.id} failed: {task.error}")
        else:
            self.logger.debug(f"Task {task.id} completed successfully")
            
        return result
    
    def _call_with_retry(self, 
                       client: APIClient, 
                       prompt: str, 
                       input_text: str,
                       max_retries: Optional[int] = None) -> Dict[str, Any]:
        """API call with retries (optimized)"""
        effective_max_retries = max_retries if max_retries is not None else self.max_retries
        last_result = {}

        for attempt in range(effective_max_retries + 1):

            last_result = client.call_api(prompt, input_text)
            
            if last_result.get('success'):
                if attempt > 0:
                    self.logger.info(f"Retry succeeded, attempts: {attempt + 1}")
                return last_result
            
            if attempt < effective_max_retries:
                self.stats['retry_requests'] += 1
                wait_time = self.retry_delay * (2 ** attempt)
                self.logger.warning(
                    f"Call failed, retrying in {wait_time:.2f}s ({attempt + 1}/{effective_max_retries}). "
                    f"Error: {last_result.get('error')}"
                )
                time.sleep(wait_time)
        
        self.logger.error(f"All retries failed, final error: {last_result.get('error')}")
        return last_result # Return the last failed attempt
    
    def _get_client(self, client_name: Optional[str] = None) -> Optional[APIClient]:
        """Get a client"""
        if client_name and client_name in self.clients:
            return self.clients[client_name]
        return self.default_client
    
    def get_stats(self) -> Dict[str, Any]:
        """Get statistics"""
        total = self.stats['total_requests']
        success_rate = (self.stats['successful_requests'] / total) if total > 0 else 0
        
        default_client_name = next(
            (name for name, client in self.clients.items() if client == self.default_client), 
            None
        )

        stats = {
            **self.stats,
            'success_rate': f"{success_rate:.2%}",
            'clients': list(self.clients.keys()),
            'default_client': default_client_name
        }
        
        self.logger.debug(f"API statistics: {stats}")
        return stats

# Convenience factory function
def create_api_manager(config: Dict[str, Any], **kwargs) -> APIManager:
    """Create and set up an API manager"""
    logger = get_logger('api_manager_factory')
    logger.info("Creating API manager")
    
    manager = APIManager(**kwargs)
    manager.setup_clients(config)
    
    logger.info(f"API manager created, number of clients: {len(manager.clients)}")
    return manager