from app.adapters.brokers.base import FileAdapter
from app.adapters.brokers.wealthsimple_csv import WealthsimpleCsv

FILE_ADAPTERS: dict[str, FileAdapter] = {adapter.key: adapter for adapter in (WealthsimpleCsv(),)}
