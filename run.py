"""
Точка входа на хостинге: поднимаем приёмник GRAM, затем сам сервер.

Отдельный файл нужен, чтобы server.py остался тем же, чем был, —
обычным сервером, который запускается и без кошелька.
"""
import runpy

import wallet

wallet.start()
runpy.run_path("server.py", run_name="__main__")
