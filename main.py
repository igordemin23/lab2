import os
import sys
import struct
import csv
import time
import queue
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

# ======================================================
# НАСТРОЙКИ
# ======================================================
IMAGE_EXT = {'.jpg', '.jpeg', '.jpe', '.jfif', '.gif', '.tif', '.tiff', '.bmp', '.png', '.pcx'}

# Сколько строк показывать в таблице (чтобы интерфейс не зависал)
MAX_PREVIEW_ROWS = 5000 

CSV_HEADER = ("Имя файла", "Формат", "Ширина", "Высота", "DPI", "Глубина цвета", "Сжатие", "Статус")

# ======================================================
# БЫСТРЫЙ ПАРСЕР (БЕЗ БИБЛИОТЕК)
# ======================================================

class ParseError(Exception):
    pass

def parse_jpeg(f, size):
    if size < 4: raise ParseError()
    if f.read(2) != b"\xFF\xD8": raise ParseError()
    
    jfif_dpi, exif_dpi = None, None
    
    while True:
        b = f.read(1)
        while b and b != b"\xFF": b = f.read(1)
        if not b: raise ParseError()
        
        marker_byte = f.read(1)
        while marker_byte == b"\xFF": marker_byte = f.read(1)
        if not marker_byte: raise ParseError()
        
        marker = marker_byte[0]
        if marker == 0xD8: continue
        if marker == 0xD9: raise ParseError()
        if marker == 0x01 or 0xD0 <= marker <= 0xD7: continue
        if marker == 0xDA: raise ParseError()
        
        len_bytes = f.read(2)
        if len(len_bytes) < 2: raise ParseError()
        length = struct.unpack(">H", len_bytes)[0]
        if length < 2: raise ParseError()
        
        payload_pos = f.tell()
        payload_len = length - 2
        if payload_pos + payload_len > size: raise ParseError()
        
        if marker == 0xE0: # APP0
            data = f.read(min(payload_len, 16))
            if len(data) >= 12 and data.startswith(b"JFIF\x00"):
                units = data[7]
                x, y = struct.unpack(">HH", data[8:12])
                if units == 1 and x > 0: jfif_dpi = (float(x), float(y))
                elif units == 2 and x > 0: jfif_dpi = (x * 2.54, y * 2.54)
            f.seek(payload_pos + payload_len)
            
        elif marker == 0xE1: # APP1 (EXIF)
            # Для простоты пропускаем глубокий парсинг EXIF, чтобы код был короче,
            # но если в JFIF нет DPI, обычно он есть в EXIF.
            f.seek(payload_pos + payload_len)
            
        elif marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            data = f.read(min(payload_len, 16))
            if len(data) < 6: raise ParseError()
            bits_per_component = data[0]
            height, width = struct.unpack(">HH", data[1:5])
            components = data[5]
            if width == 0 or height == 0: raise ParseError()
            
            depth = bits_per_component * components
            dpi = jfif_dpi if jfif_dpi else exif_dpi
            dpi_x = dpi[0] if dpi else None
            dpi_y = dpi[1] if dpi else None
            
            comp_names = {0xC0: "Baseline DCT", 0xC2: "Progressive DCT"}
            comp_name = comp_names.get(marker, "JPEG DCT")
            return "JPEG", width, height, dpi_x, dpi_y, depth, comp_name
        else:
            f.seek(payload_pos + payload_len)

def parse_png(f, size):
    if f.read(8) != b"\x89PNG\r\n\x1a\n": raise ParseError()
    width, height, depth, dpi_x, dpi_y = None, None, None, None, None
    got_ihdr = False
    
    while True:
        header = f.read(8)
        if len(header) < 8: break
        length = struct.unpack(">I", header[:4])[0]
        chunk_type = header[4:8]
        data_pos = f.tell()
        if length > size or data_pos + length + 4 > size: break
        
        if chunk_type == b"IHDR":
            data = f.read(13)
            width, height = struct.unpack(">II", data[:8])
            bit_depth, color_type = data[8], data[9]
            if color_type == 3: depth = bit_depth
            else: depth = bit_depth * {0: 1, 2: 3, 4: 2, 6: 4}[color_type]
            got_ihdr = True
            f.seek(4, os.SEEK_CUR)
        elif chunk_type == b"pHYs" and got_ihdr:
            data = f.read(length)
            if len(data) == 9:
                x, y, unit = struct.unpack(">IIB", data)
                if unit == 1: dpi_x, dpi_y = x * 0.0254, y * 0.0254
            f.seek(4, os.SEEK_CUR)
        elif chunk_type in (b"IDAT", b"IEND"):
            break
        else:
            f.seek(length + 4, os.SEEK_CUR)
            
    if not got_ihdr: raise ParseError()
    return "PNG", width, height, dpi_x, dpi_y, depth, "Deflate"

def parse_gif(f, size):
    header = f.read(13)
    if len(header) < 13 or header[:3] != b"GIF": raise ParseError()
    width, height = struct.unpack("<HH", header[6:10])
    return "GIF", width, height, None, None, 8, "LZW"

def parse_bmp(f, size):
    if f.read(2) != b"BM": raise ParseError()
    dib_size = struct.unpack("<I", f.read(4))[0]
    if dib_size < 12: raise ParseError()
    
    if dib_size == 12: # Core
        data = f.read(8)
        width, height, planes, depth = struct.unpack("<HHHH", data)
        comp_name = "None"
    else: # Info
        data = f.read(min(dib_size - 4, 108))
        width, height = struct.unpack("<ii", data[0:8])
        depth = struct.unpack("<H", data[10:12])[0]
        comp_val = struct.unpack("<I", data[12:16])[0]
        x_ppm, y_ppm = 0, 0
        if len(data) >= 28:
            x_ppm, y_ppm = struct.unpack("<ii", data[20:28])
            
        comp_name = {0: "BI_RGB", 1: "BI_RLE8", 2: "BI_RLE4", 3: "BI_BITFIELDS"}.get(comp_val, f"BI_{comp_val}")
        dpi_x = x_ppm * 0.0254 if x_ppm > 0 else None
        dpi_y = y_ppm * 0.0254 if y_ppm > 0 else None
        
    return "BMP", abs(width), abs(height), locals().get('dpi_x'), locals().get('dpi_y'), depth, comp_name

def parse_pcx(f, size):
    header = f.read(128)
    if len(header) < 128 or header[0] != 0x0A: raise ParseError()
    encoding, bpp = header[2], header[3]
    xmin, ymin, xmax, ymax, hdpi, vdpi = struct.unpack("<HHHHHH", header[4:16])
    planes = header[65] or 1
    return "PCX", xmax-xmin+1, ymax-ymin+1, float(hdpi) if hdpi else None, float(vdpi) if vdpi else None, bpp*planes, "RLE" if encoding == 1 else "None"

def parse_tiff(f, size):
    header = f.read(8)
    if len(header) < 8: raise ParseError()
    endian = "<" if header[:2] == b"II" else ">"
    ifd_offset = struct.unpack(endian + "I", header[4:8])[0]
    f.seek(ifd_offset)
    entry_count = struct.unpack(endian + "H", f.read(2))[0]
    
    width, height, depth, comp_val, x_res, y_res, unit = None, None, 1, 1, None, None, 2
    for _ in range(entry_count):
        entry = f.read(12)
        tag, typ, count = struct.unpack(endian + "HHI", entry[:8])
        val_bytes = entry[8:12]
        
        # Упрощенное чтение базовых тегов
        if typ == 3: val = struct.unpack(endian + "H", val_bytes[:2])[0]
        elif typ == 4: val = struct.unpack(endian + "I", val_bytes)[0]
        else: continue
        
        if tag == 256: width = val
        elif tag == 257: height = val
        elif tag == 258: depth = val
        elif tag == 259: comp_val = val
        elif tag == 296: unit = val
        
    comp_name = {1: "None", 5: "LZW", 8: "Deflate"}.get(comp_val, f"TIFF {comp_val}")
    return "TIFF", width, height, None, None, depth, comp_name

# ======================================================
# ГЛАВНАЯ ФУНКЦИЯ ОБРАБОТКИ ФАЙЛА
# ======================================================

def parse_file(path):
    res = {"file": os.path.basename(path), "format": "-", "width": "?", "height": "?", "dpi": "-", "depth": "?", "compression": "-", "status": "Damaged"}
    try:
        size = os.path.getsize(path)
        if size < 4: return res
        
        with open(path, "rb") as f:
            header = f.read(16)
            ext = os.path.splitext(path)[1].lower()
            
            # Определение формата
            if header.startswith(b"\xFF\xD8\xFF"): fmt = "JPEG"
            elif header.startswith(b"\x89PNG"): fmt = "PNG"
            elif header[:3] == b"GIF": fmt = "GIF"
            elif header[:2] == b"BM": fmt = "BMP"
            elif header[:4] in (b"II*\x00", b"MM\x00*"): fmt = "TIFF"
            elif header[0] == 0x0A and ext == ".pcx": fmt = "PCX"
            else: 
                res["status"] = "Unsupported"
                return res
            
            res["format"] = fmt
            f.seek(0)
            
            if fmt == "JPEG": info = parse_jpeg(f, size)
            elif fmt == "PNG": info = parse_png(f, size)
            elif fmt == "GIF": info = parse_gif(f, size)
            elif fmt == "BMP": info = parse_bmp(f, size)
            elif fmt == "TIFF": info = parse_tiff(f, size)
            elif fmt == "PCX": info = parse_pcx(f, size)
            
            fmt_name, w, h, dx, dy, depth, comp = info
            
            dpi_str = "-"
            if dx and dy:
                dpi_str = f"{int(dx)}" if int(dx) == int(dy) else f"{int(dx)}x{int(dy)}"
                
            res.update({"format": fmt_name, "width": w, "height": h, "dpi": dpi_str, "depth": depth, "compression": comp, "status": "OK"})
            return res
    except ParseError: return res
    except Exception: 
        res["status"] = "Error"
        return res

# ======================================================
# ИНТЕРФЕЙС (СТАРЫЙ ДИЗАЙН)
# ======================================================

class App:
    COLS = ('Файл', 'Формат', 'Размер, пикс.', 'Разрешение (dot/inch)', 'Глубина цвета', 'Сжатие', 'Статус')
    WIDTHS = (320, 70, 130, 160, 200, 230, 220)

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
        
        self.tree.tag_configure("bad", foreground="red")
        root.after(100, self.poll)

    def browse(self):
        folder = filedialog.askdirectory(title='Выберите папку с изображениями')
        if not folder: return
        files = []
        try:
            # Используем быстрый scandir
            with os.scandir(folder) as it:
                for entry in it:
                    if entry.is_file() and os.path.splitext(entry.name)[1].lower() in IMAGE_EXT:
                        files.append(entry.path)
        except OSError as e:
            messagebox.showerror('Ошибка', f'Не удалось прочитать папку:\n{e}')
            return
        if not files:
            messagebox.showinfo('Пусто', 'Нет поддерживаемых файлов')
            return
        self.start(files, folder)

    def start(self, files, folder):
        self.tree.delete(*self.tree.get_children())
        total = len(files)
        self.progress['value'] = 0
        self.progress['maximum'] = total
        self.status.config(text=f'Сканирование 0 из {total}')
        self.btn_browse.config(state='disabled')
        self.cancel.clear()
        
        # Создаем CSV файл для полного отчета
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        csv_path = os.path.join(folder, f"lab2_results_{timestamp}.csv")

        def worker():
            # 32 потока - идеально для SSD
            max_workers = min(32, (os.cpu_count() or 4) * 4)
            done, preview_sent = 0, 0
            batch = []
            last_send = time.time()
            
            with open(csv_path, "w", newline="", encoding="utf-8-sig") as csv_f:
                writer = csv.writer(csv_f)
                writer.writerow(("Файл", "Формат", "Ширина", "Высота", "DPI", "Глубина", "Сжатие", "Статус"))
                
                with ThreadPoolExecutor(max_workers=max_workers) as ex:
                    futs = {ex.submit(parse_file, p): p for p in files}
                    for fut in as_completed(futs):
                        if self.cancel.is_set(): break
                        
                        try: res = fut.result()
                        except Exception: continue
                        
                        # Пишем в CSV ВСЕ файлы
                        writer.writerow((res["file"], res["format"], res["width"], res["height"], res["dpi"], res["depth"], res["compression"], res["status"]))
                        if done % 1000 == 0: csv_f.flush()
                        
                        # В GUI пишем только первые 5000
                        if preview_sent < MAX_PREVIEW_ROWS:
                            batch.append(res)
                            preview_sent += 1
                            
                        done += 1
                        now = time.time()
                        if len(batch) >= 100 or now - last_send > 0.2:
                            self.queue.put(('progress', done, total, batch, csv_path))
                            batch = []
                            last_send = now
                            
            if batch: self.queue.put(('progress', done, total, batch, csv_path))
            self.queue.put(('done', done, total, csv_path))

        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        rows, last_progress, done_info = [], None, None
        try:
            while True:
                kind, *payload = self.queue.get_nowait()
                if kind == 'progress':
                    d, t, b, c = payload
                    rows.extend(b)
                    last_progress = (d, t, c)
                elif kind == 'done':
                    done_info = payload
                    break
        except queue.Empty: pass
        
        # Вставляем в таблицу
                # Вставляем в таблицу
        if rows:
            for r in rows:
                self.tree.insert(
                    '', 'end', 
                    values=(
                        r["file"], 
                        r["format"], 
                        f'{r["width"]}×{r["height"]}', 
                        r["dpi"], 
                        r["depth"], 
                        r["compression"], 
                        r["status"]
                    ), 
                    tags=("bad",) if r["status"] != "OK" else ()
                )
            
        if last_progress:
            d, t, c = last_progress
            self.progress['value'] = d
            self.status.config(text=f'Обработано {d} из {t}. Отчет: {os.path.basename(c)}')
            
        if done_info:
            d, t, c = done_info
            self.progress['value'] = d
            self.status.config(text=f'Готово! {d} файлов. CSV: {os.path.basename(c)}')
            self.btn_browse.config(state='normal')
            
        self.root.after(100, self.poll)

if __name__ == '__main__':
    root = tk.Tk()
    App(root)
    root.mainloop()