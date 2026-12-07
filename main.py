# Лабораторная работа 2. Чтение информации из графических файлов.
# Форматы: BMP, PNG, JPEG, GIF, TIFF, PCX.
# Метаданные берём через Pillow; сжатие BMP/PCX и dpi PCX — читаем вручную
# по спецификации (это не библиотека, а struct.unpack по смещениям).

import os
import sys
import struct
import threading
import queue
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None     # не ругаемся на очень большие картинки,
                                       # мы всё равно читаем только заголовок
except ImportError:
    print("Установите Pillow:  py -m pip install Pillow")
    sys.exit(1)

IMAGE_EXT = {'.jpg', '.jpeg', '.jpe', '.jfif',
             '.gif', '.tif', '.tiff', '.bmp', '.png', '.pcx'}


# ---------- маленькие ручные чтения заголовков ----------

def read_bytes(path, offset, length):
    try:
        with open(path, 'rb') as f:
            f.seek(offset)
            return f.read(length)
    except OSError:
        return b''


def bmp_compression(path):
    b = read_bytes(path, 30, 4)
    if len(b) < 4:
        return '?'
    code = struct.unpack('<I', b)[0]
    return {
        0: 'BI_RGB', 1: 'BI_RLE8', 2: 'BI_RLE4',
        3: 'BI_BITFIELDS', 4: 'BI_JPEG', 5: 'BI_PNG',
    }.get(code, f'код {code}')


def pcx_header(path):
    """Возвращает (width, height, compression, depth_bits, dpi) или None."""
    hdr = read_bytes(path, 0, 128)
    if len(hdr) < 128 or hdr[0] != 0x0A:
        return None
    encoding = hdr[2]                 # 1 = RLE, 0 = без сжатия
    bpp = hdr[3]                      # бит на плоскость
    xmin, ymin, xmax, ymax, hdpi, vdpi = struct.unpack('<HHHHHH', hdr[4:16])
    planes = hdr[65]
    w = xmax - xmin + 1
    h = ymax - ymin + 1
    return {
        'width': w, 'height': h,
        'compression': 'RLE' if encoding == 1 else 'без сжатия',
        'depth_bits': bpp * planes,
        'dpi': (hdpi, vdpi) if hdpi and vdpi else None,
    }


def mode_to_depth(mode):
    return {
        '1': 1,
        'L': 8, 'P': 8,
        'LA': 16,
        'I;16': 16, 'I;16B': 16, 'I': 32,
        'RGB': 24, 'YCbCr': 24,
        'RGBA': 32, 'RGBX': 32, 'CMYK': 32,
    }.get(mode)


# ---------- основной разбор одного файла ----------

def probe(path):
    info = {
        'name': os.path.basename(path),
        'format': '—', 'dims': '—', 'dpi': '—',
        'depth': '—', 'compression': '—', 'status': 'OK',
    }
    try:
        ext = os.path.splitext(path)[1].lower()
        head1 = read_bytes(path, 0, 1)
        if len(head1) == 0:
            info['status'] = 'Файл повреждён: слишком мал'
            return info

        # ----- PCX разбираем вручную (Pillow не отдаёт compression/dpi) -----
        if ext == '.pcx' or head1 == b'\x0A':
            ph = pcx_header(path)
            if ph is None:
                info['status'] = 'Файл повреждён: короткий заголовок'
                return info
            info['format'] = 'PCX'
            info['dims'] = f"{ph['width']} × {ph['height']}"
            info['dpi'] = (f"{ph['dpi'][0]} × {ph['dpi'][1]}"
                           if ph['dpi'] else 'не задано')
            info['depth'] = f"{ph['depth_bits']} бит"
            info['compression'] = ph['compression']
            return info

        # ----- остальные форматы через Pillow -----
        with Image.open(path) as im:
            info['format'] = im.format or '?'
            info['dims'] = f'{im.width} × {im.height}'

            # dpi
            dpi = im.info.get('dpi')
            if dpi and dpi[0] and dpi[1]:
                info['dpi'] = f'{float(dpi[0]):.0f} × {float(dpi[1]):.0f}'
            else:
                # запасной вариант — EXIF (актуально для JPEG с камер)
                try:
                    exif = im.getexif()
                    xr, yr = exif.get(282), exif.get(283)
                    unit = exif.get(296, 2)   # 2 = дюйм, 3 = см
                    if xr and yr:
                        m = 2.54 if unit == 3 else 1.0
                        info['dpi'] = f'{xr*m:.0f} × {yr*m:.0f}'
                except Exception:
                    pass
                if info['dpi'] == '—':
                    info['dpi'] = 'не задано'

            # глубина
            d = mode_to_depth(im.mode)
            info['depth'] = f'{d} бит ({im.mode})' if d else im.mode

            # сжатие
            fmt = im.format
            if fmt == 'BMP':
                info['compression'] = bmp_compression(path)
            elif fmt == 'PNG':
                info['compression'] = 'Deflate (zlib)'
            elif fmt == 'GIF':
                info['compression'] = 'LZW'
            elif fmt == 'JPEG':
                prog = im.info.get('progressive') or im.info.get('progression')
                info['compression'] = ('Progressive DCT (Huffman)'
                                       if prog else 'Baseline DCT (Huffman)')
            elif fmt == 'TIFF':
                comp = str(im.info.get('compression', 'raw'))
                info['compression'] = {
                    'raw': 'без сжатия',
                    'tiff_lzw': 'LZW',
                    'tiff_adobe_deflate': 'Deflate',
                    'packbits': 'PackBits',
                    'jpeg': 'JPEG',
                    'group3': 'CCITT Group 3',
                    'group4': 'CCITT Group 4',
                }.get(comp, comp)
    except Exception as e:
        info['status'] = f'Файл повреждён: {type(e).__name__}'
    return info


# ---------- интерфейс ----------

class App:
    COLS = ('Файл', 'Формат', 'Размер, пикс.', 'Разрешение, dpi',
            'Глубина цвета', 'Сжатие', 'Статус')
    WIDTHS = (320, 70, 130, 140, 200, 230, 220)

    def __init__(self, root):
        self.root = root
        root.title('Лабораторная работа 2 — информация об изображениях')
        root.geometry('1200x700')

        self.queue = queue.Queue()
        self.cancel = threading.Event()

        top = tk.Frame(root)
        top.pack(fill='x', padx=10, pady=8)
        self.btn_browse = tk.Button(top, text='Выбрать папку…', command=self.browse)
        self.btn_browse.pack(side='left')
        self.btn_cancel = tk.Button(top, text='Отмена', state='disabled',
                                    command=self.on_cancel)
        self.btn_cancel.pack(side='left', padx=8)
        self.progress = ttk.Progressbar(top, mode='determinate')
        self.progress.pack(side='left', fill='x', expand=True, padx=8)
        self.status = tk.Label(top, text='Выберите папку с изображениями', anchor='w')
        self.status.pack(side='left')

        body = tk.Frame(root)
        body.pack(fill='both', expand=True, padx=10, pady=(0, 10))
        self.tree = ttk.Treeview(body, columns=self.COLS, show='headings')
        for c, w in zip(self.COLS, self.WIDTHS):
            self.tree.heading(c, text=c)
            self.tree.column(c, width=w, anchor='w')
        vsb = ttk.Scrollbar(body, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side='left', fill='both', expand=True)
        vsb.pack(side='right', fill='y')

        root.after(100, self.poll)

    def browse(self):
        folder = filedialog.askdirectory(title='Выберите папку с изображениями')
        if not folder:
            return
        files = []
        try:
            for name in os.listdir(folder):
                full = os.path.join(folder, name)
                if os.path.isfile(full) and os.path.splitext(name)[1].lower() in IMAGE_EXT:
                    files.append(full)
        except OSError as e:
            messagebox.showerror('Ошибка', f'Не удалось прочитать папку:\n{e}')
            return
        if not files:
            messagebox.showinfo('Пусто',
                'В выбранной папке нет файлов поддерживаемых форматов')
            return
        self.start(files)

    def start(self, files):
        self.tree.delete(*self.tree.get_children())
        total = len(files)
        self.progress['value'] = 0
        self.progress['maximum'] = total
        self.status.config(text=f'Сканирование 0 из {total}')
        self.btn_browse.config(state='disabled')
        self.btn_cancel.config(state='normal')
        self.cancel.clear()

        def worker():
            n = min(8, os.cpu_count() or 4)
            with ThreadPoolExecutor(max_workers=n) as ex:
                futs = {ex.submit(probe, p): p for p in files}
                done = 0
                for fut in as_completed(futs):
                    if self.cancel.is_set():
                        break
                    try:
                        info = fut.result()
                    except Exception as e:
                        info = {'name': os.path.basename(futs[fut]),
                                'format': '—', 'dims': '—', 'dpi': '—',
                                'depth': '—', 'compression': '—',
                                'status': f'Ошибка: {e}'}
                    done += 1
                    self.queue.put(('row', info))
                    self.queue.put(('progress', (done, total)))
            self.queue.put(('done', None))

        threading.Thread(target=worker, daemon=True).start()

    def on_cancel(self):
        self.cancel.set()
        self.status.config(text='Отмена…')

    def poll(self):
        # вставляем пачками, чтобы UI не подвис
        rows, last_progress = [], None
        try:
            while len(rows) < 500:
                kind, payload = self.queue.get_nowait()
                if kind == 'row':
                    rows.append(payload)
                elif kind == 'progress':
                    last_progress = payload
                elif kind == 'done':
                    self.flush(rows)
                    self.btn_browse.config(state='normal')
                    self.btn_cancel.config(state='disabled')
                    n = len(self.tree.get_children())
                    self.status.config(
                        text=(f'Отменено. Показано файлов: {n}'
                              if self.cancel.is_set()
                              else f'Готово. Обработано файлов: {n}'))
                    self.root.after(100, self.poll)
                    return
        except queue.Empty:
            pass
        self.flush(rows)
        if last_progress:
            d, t = last_progress
            self.progress['value'] = d
            self.status.config(text=f'Обработано {d} из {t}')
        self.root.after(100, self.poll)

    def flush(self, rows):
        for i in rows:
            self.tree.insert('', 'end', values=(
                i['name'], i['format'], i['dims'], i['dpi'],
                i['depth'], i['compression'], i['status']))


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()