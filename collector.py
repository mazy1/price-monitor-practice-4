import logging
import threading

from prices import CollectionError, WebPrices


LOG = logging.getLogger(__name__)


class Collector:
    def __init__(self, storage, price_client=WebPrices):
        self.storage = storage
        self.price_client = price_client
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.worker = None
        self.scheduler = threading.Thread(target=self.schedule_loop, name="schedule", daemon=True)

    def start_scheduler(self):
        self.scheduler.start()

    def schedule_loop(self):
        while not self.stop_event.wait(4):
            try:
                self.start("scheduled")
            except Exception:
                LOG.exception("Ошибка запуска сбора по расписанию")

    def start(self, trigger):
        with self.lock:
            if self.stop_event.is_set() or (self.worker is not None and self.worker.is_alive()):
                return None
            batch = self.storage.claim(trigger)
            if batch is None:
                return None
            run, offers = batch
            self.worker = threading.Thread(target=self.collect, args=(run, offers), name="prices", daemon=True)
            try:
                self.worker.start()
            except RuntimeError:
                self.storage.finish(run, interrupted=True)
                raise
            return run

    def collect(self, run, offers):
        interrupted = True
        try:
            prices = self.price_client()
            for offer in offers:
                if self.stop_event.is_set():
                    break
                try:
                    value = prices.price(offer)
                except CollectionError as error:
                    LOG.warning("Сбор %s, карточка %s (%s): %s", run, offer["id"], offer["store"], error)
                    active = self.storage.record(run, offer["id"], error=str(error))
                else:
                    LOG.info("Сбор %s, карточка %s (%s): %s коп.", run, offer["id"], offer["store"], value)
                    active = self.storage.record(run, offer["id"], price=value)
                if not active:
                    break
            else:
                interrupted = False
        except Exception:
            LOG.exception("Сбор %s прерван внутренней ошибкой", run)
        finally:
            try:
                self.storage.finish(run, interrupted)
            except Exception:
                LOG.exception("Не удалось закрыть запуск %s", run)

    def stop(self):
        self.stop_event.set()
        if self.scheduler.is_alive():
            self.scheduler.join()
        if self.worker and self.worker.is_alive():
            self.worker.join()
