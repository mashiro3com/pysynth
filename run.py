import math
import struct
import sys
import time
import os
import configparser
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, scrolledtext
import threading

import numpy as np
import pyaudio
import mido
import rtmidi
import logging
import queue

CONFIG_FILE = "config.ini"
config = configparser.ConfigParser()

DEFAULT_CONFIG = {
    'Audio': {
        'RATE': 44100,
        'CHUNK': 512,
        'DEFAULT_VELOCITY': 440
    },
    'Envelope': {
        'ATTACK_TIME': 0.0,
        'DECAY_TIME': 1.0,
        'SUSTAIN_LEVEL': 1.0,
        'RELEASE_TIME': 0.01
    },
    'Midi': {
        'DEVICE_NAME': "Keystation 61 MK3"
    }
}

def load_config():
    config.read(CONFIG_FILE)
    for section, defaults in DEFAULT_CONFIG.items():
        if section not in config:
            config[section] = {}
        for key, value in defaults.items():
            if key not in config[section]:
                config[section][key] = str(value)

load_config()

RATE = config['Audio'].getint('RATE')
CHUNK = config['Audio'].getint('CHUNK')
DEFAULT_VELOCITY = config['Audio'].getint('DEFAULT_VELOCITY')
DEVICE_NAME = config['Midi']['DEVICE_NAME']

ATTACK_TIME = config['Envelope'].getfloat('ATTACK_TIME')
DECAY_TIME = config['Envelope'].getfloat('DECAY_TIME')
SUSTAIN_LEVEL = config['Envelope'].getfloat('SUSTAIN_LEVEL')
RELEASE_TIME = config['Envelope'].getfloat('RELEASE_TIME')

def save_config():
    with open(CONFIG_FILE, 'w') as configfile:
        config.write(configfile)

class VCO():
    def __init__(self):
        self.m = {}

    def square(self, freq=220, amp=0.1):
        if freq not in self.m:
            self.m[freq] = 0
        t0 = int(RATE / freq)
        output = np.zeros(CHUNK, dtype=np.float32)
        for n in range(CHUNK):
            if self.m[freq] >= t0 / 2:
                sign = 1
            else:
                sign = -1
            s = amp * sign
            output[n] = s
            self.m[freq] += 1
            if self.m[freq] >= t0:
                self.m[freq] = 0
        return output

    def sine(self, freq=220, amp=0.1):
        if freq not in self.m:
            self.m[freq] = 0.0
        output = np.zeros(CHUNK, dtype=np.float32)
        phase_increment = 2 * np.pi * freq / RATE
        for n in range(CHUNK):
            output[n] = amp * np.sin(self.m[freq])
            self.m[freq] += phase_increment
            if self.m[freq] >= 2 * np.pi:
                self.m[freq] -= 2 * np.pi
        return output

class Envelope():
    def __init__(self):
        self.note_on_time = 0
        self.note_off_time = 0
        self.active = False

    def gate_on(self):
        self.note_on_time = time.time()
        self.active = True

    def gate_off(self):
        self.note_off_time = time.time()

    def get_amplitude(self):
        if not self.active:
            return 0.0

        now = time.time()
        time_since_on = now - self.note_on_time

        if self.note_off_time == 0:
            if time_since_on < ATTACK_TIME:
                return time_since_on / ATTACK_TIME
            elif time_since_on < ATTACK_TIME + DECAY_TIME:
                return SUSTAIN_LEVEL + (1 - SUSTAIN_LEVEL) * (1 - (time_since_on - ATTACK_TIME) / DECAY_TIME)
            else:
                return SUSTAIN_LEVEL
        else:
            time_since_off = now - self.note_off_time
            if time_since_off < RELEASE_TIME:
                return SUSTAIN_LEVEL * (1 - time_since_off / RELEASE_TIME)
            else:
                return 0.0

class MidiPlayerThread(threading.Thread):
    def __init__(self, midi_file_path, wave_type, log_queue, on_finish=None):
        super().__init__()
        self.midi_file_path = midi_file_path
        self.wave_type = wave_type
        self.stop_flag = threading.Event()
        self.log_queue = log_queue
        self.on_finish = on_finish

    def run(self):
        p = pyaudio.PyAudio()
        stream = p.open(format=pyaudio.paFloat32, channels=1, rate=RATE, output=True, frames_per_buffer=CHUNK)
        vco = VCO()
        active_notes = {}
        try:
            midi_file = mido.MidiFile(self.midi_file_path)
        except Exception as e:
            self.log_queue.put(f"Error opening MIDI file: {e}")
            return

        try:
            for msg in midi_file:
                if self.stop_flag.is_set():
                    break
                time_to_wait = msg.time
                start_time = time.time()

                while time_to_wait > 0:
                    if self.stop_flag.is_set():
                        break
                    mixed_data = np.zeros(CHUNK, dtype=np.float32)
                    for note_num, (freq, envelope) in active_notes.items():
                        if self.wave_type == "sine":
                            waveform = vco.sine(freq=freq, amp=0.5)
                        elif self.wave_type == "square":
                            waveform = vco.square(freq=freq, amp=0.5)

                        amp_multiplier = envelope.get_amplitude()
                        waveform *= amp_multiplier
                        mixed_data += waveform

                    max_amplitude = np.max(np.abs(mixed_data))
                    if max_amplitude > 1.0:
                        mixed_data /= max_amplitude

                    data = mixed_data.astype(np.float32).tobytes()
                    try:
                        stream.write(data)
                    except OSError as e:
                        if e.args[0] == -9985:
                            break
                        else:
                            raise

                    time_elapsed = time.time() - start_time
                    time_to_wait -= CHUNK / RATE
                    if time_to_wait < 0:
                        time_to_wait = 0

                if msg.type == 'note_on':
                    if msg.velocity > 0:
                        freq = DEFAULT_VELOCITY * (2**((msg.note - 69) / 12))
                        envelope = Envelope()
                        envelope.gate_on()
                        active_notes[msg.note] = (freq, envelope)
                        self.log_queue.put(f"[MIDI Player] Note On: {msg.note}, Freq: {freq}")
                elif msg.type == 'note_off':
                    if msg.note in active_notes:
                        active_notes[msg.note][1].gate_off()
                        self.log_queue.put(f"[MIDI Player] Note Off: {msg.note}")

                notes_to_remove = [note for note, (freq, env) in active_notes.items() if env.get_amplitude() <= 0]
                for note in notes_to_remove:
                    del active_notes[note]

        except KeyboardInterrupt:
            self.log_queue.put("MIDI playback interrupted by user.")
        except OSError as e:
            self.log_queue.put(f"Audio stream error: {e}")
        except Exception as e:
            self.log_queue.put(f"An unexpected error occurred during MIDI playback: {e}")
        finally:
            stream.stop_stream()
            stream.close()
            p.terminate()
            self.log_queue.put("MIDI playback finished.")
            if self.on_finish:
                self.on_finish()

    def stop(self):
        self.stop_flag.set()

def _run_live_midi(wave_type, selected_device_name, stop_flag, log_queue):
    p = pyaudio.PyAudio()
    stream = p.open(format=pyaudio.paFloat32, channels=1, rate=RATE, output=True, frames_per_buffer=CHUNK)
    vco = VCO()
    active_notes = {}

    midi_in = rtmidi.MidiIn()
    ports = midi_in.get_ports()

    if ports:
        log_queue.put("Available MIDI input ports:")
        for i, port_name in enumerate(ports):
            log_queue.put(f"{i}: {port_name}")

        try:
            port_index = -1
            for i, name in enumerate(ports):
                if selected_device_name.encode() in name.encode():
                    port_index = i
                    break
            if port_index != -1:
                midi_in.open_port(port_index)
                log_queue.put(f"Opened MIDI input: {ports[port_index]}")
            else:
                midi_in.open_virtual_port("MySynth Input")
                log_queue.put(f"Opened virtual MIDI input: MySynth Input")
        except rtmidi.InvalidPortError:
            log_queue.put(f"Could not open MIDI port. Please check your MIDI device.")
            return

        try:
            while not stop_flag.is_set():
                message = midi_in.get_message()
                if message:
                    midi_data, _ = message
                    status = midi_data[0]
                    note_num = midi_data[1]
                    velocity = midi_data[2]

                    if status == 144 and velocity > 0:
                        freq = DEFAULT_VELOCITY * (2**((note_num - 69) / 12))
                        envelope = Envelope()
                        envelope.gate_on()
                        active_notes[note_num] = (freq, envelope)
                        log_queue.put(f"[Live MIDI] Note On: {note_num}, Freq: {freq}")
                    elif status == 128 or (status == 144 and velocity == 0):
                        if note_num in active_notes:
                            active_notes[note_num][1].gate_off()
                            log_queue.put(f"[Live MIDI] Note Off: {note_num}")

                mixed_data = np.zeros(CHUNK, dtype=np.float32)
                for note_num, (freq, envelope) in active_notes.items():
                    if wave_type == "sine":
                        waveform = vco.sine(freq=freq, amp=0.5)
                    elif wave_type == "square":
                        waveform = vco.square(freq=freq, amp=0.5)

                    amp_multiplier = envelope.get_amplitude()
                    waveform *= amp_multiplier
                    mixed_data += waveform

                max_amplitude = np.max(np.abs(mixed_data))
                if max_amplitude > 1.0:
                    mixed_data /= max_amplitude

                data = mixed_data.astype(np.float32).tobytes()
                try:
                    stream.write(data)
                except OSError as e:
                    if e.args[0] == -9985:
                        break
                    else:
                        raise

                notes_to_remove = [note for note, (freq, env) in active_notes.items() if env.get_amplitude() <= 0]
                for note in notes_to_remove:
                    del active_notes[note]

                time.sleep(0.001)

        except KeyboardInterrupt:
            log_queue.put("Stopping live MIDI...")
        finally:
            midi_in.close_port()
            del midi_in
    else:
        log_queue.put("No MIDI input ports found.")

    stream.stop_stream()
    stream.close()
    p.terminate()
    log_queue.put("Live MIDI stream stopped.")

class ConfigWindow(tk.Toplevel):
    def __init__(self, parent):
        super().__init__(parent)
        self.title("Configuration")
        self.parent = parent

        ttk.Label(self, text="Audio Settings", font=('TkDefaultFont', 12, 'bold')).grid(row=0, column=0, columnspan=2, pady=10)
        ttk.Label(self, text="Rate:").grid(row=1, column=0, sticky="e")
        self.rate_var = tk.StringVar(value=str(RATE))
        ttk.Entry(self, textvariable=self.rate_var).grid(row=1, column=1, sticky="w")

        ttk.Label(self, text="Chunk Size:").grid(row=2, column=0, sticky="e")
        self.chunk_var = tk.StringVar(value=str(CHUNK))
        ttk.Entry(self, textvariable=self.chunk_var).grid(row=2, column=1, sticky="w")

        ttk.Label(self, text="Default Velocity:").grid(row=3, column=0, sticky="e")
        self.default_velocity_var = tk.StringVar(value=str(DEFAULT_VELOCITY))
        ttk.Entry(self, textvariable=self.default_velocity_var).grid(row=3, column=1, sticky="w")

        ttk.Label(self, text="Envelope Settings", font=('TkDefaultFont', 12, 'bold')).grid(row=4, column=0, columnspan=2, pady=10)
        ttk.Label(self, text="Attack Time:").grid(row=5, column=0, sticky="e")
        self.attack_time_var = tk.StringVar(value=str(ATTACK_TIME))
        ttk.Entry(self, textvariable=self.attack_time_var).grid(row=5, column=1, sticky="w")

        ttk.Label(self, text="Decay Time:").grid(row=6, column=0, sticky="e")
        self.decay_time_var = tk.StringVar(value=str(DECAY_TIME))
        ttk.Entry(self, textvariable=self.decay_time_var).grid(row=6, column=1, sticky="w")

        ttk.Label(self, text="Sustain Level:").grid(row=7, column=0, sticky="e")
        self.sustain_level_var = tk.StringVar(value=str(SUSTAIN_LEVEL))
        ttk.Entry(self, textvariable=self.sustain_level_var).grid(row=7, column=1, sticky="w")

        ttk.Label(self, text="Release Time:").grid(row=8, column=0, sticky="e")
        self.release_time_var = tk.StringVar(value=str(RELEASE_TIME))
        ttk.Entry(self, textvariable=self.release_time_var).grid(row=8, column=1, sticky="w")

        ttk.Button(self, text="Save", command=self.save_config).grid(row=9, column=0, columnspan=2, pady=10)

        self.grab_set()
        self.focus_set()
        self.transient(parent)
        parent.wait_window(self)

    def save_config(self):
        try:
            config['Audio']['RATE'] = self.rate_var.get()
            config['Audio']['CHUNK'] = self.chunk_var.get()
            config['Audio']['DEFAULT_VELOCITY'] = self.default_velocity_var.get()
            config['Envelope']['ATTACK_TIME'] = self.attack_time_var.get()
            config['Envelope']['DECAY_TIME'] = self.decay_time_var.get()
            config['Envelope']['SUSTAIN_LEVEL'] = self.sustain_level_var.get()
            config['Envelope']['RELEASE_TIME'] = self.release_time_var.get()
            save_config()

            global RATE, CHUNK, DEFAULT_VELOCITY, ATTACK_TIME, DECAY_TIME, SUSTAIN_LEVEL, RELEASE_TIME
            RATE = int(self.rate_var.get())
            CHUNK = int(self.chunk_var.get())
            DEFAULT_VELOCITY = int(self.default_velocity_var.get())
            ATTACK_TIME = float(self.attack_time_var.get())
            DECAY_TIME = float(self.decay_time_var.get())
            SUSTAIN_LEVEL = float(self.sustain_level_var.get())
            RELEASE_TIME = float(self.release_time_var.get())

            messagebox.showinfo("Success", "Configuration saved successfully.")
            self.destroy()
        except ValueError:
            messagebox.showerror("Error", "Invalid input. Please enter valid numbers.")

class TextHandler(logging.Handler):
    def __init__(self, text_widget):
        logging.Handler.__init__(self)
        self.text_widget = text_widget

    def emit(self, record):
        msg = self.format(record)
        self.text_widget.configure(state='normal')
        self.text_widget.insert(tk.END, msg + '\n')
        self.text_widget.see(tk.END)
        self.text_widget.configure(state='disabled')

class QueueHandler(logging.Handler):
    def __init__(self, log_queue):
        logging.Handler.__init__(self)
        self.log_queue = log_queue

    def emit(self, record):
        self.log_queue.put(self.format(record))

class MainWindow(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("PySynth")

        self.log_queue = queue.Queue()

        self.wave_type = tk.StringVar(value="sine")
        self.midi_devices = self.get_midi_devices()
        self.selected_device = tk.StringVar(self)
        if self.midi_devices:
            self.selected_device.set(DEVICE_NAME if DEVICE_NAME in self.midi_devices else self.midi_devices[0])

        self.live_midi_thread = None
        self.stop_live_midi_flag = threading.Event()
        self.midi_player_thread = None

        ttk.Label(self, text="Wave Type:").grid(row=0, column=0, sticky="e", padx=5, pady=5)
        ttk.Radiobutton(self, text="Sine", variable=self.wave_type, value="sine").grid(row=0, column=1, sticky="w", padx=5, pady=5)
        ttk.Radiobutton(self, text="Square", variable=self.wave_type, value="square").grid(row=0, column=2, sticky="w", padx=5, pady=5)

        ttk.Label(self, text="MIDI Input Device:").grid(row=1, column=0, sticky="e", padx=5, pady=5)
        if self.midi_devices:
            self.device_dropdown = ttk.Combobox(self, textvariable=self.selected_device, values=self.midi_devices)
            self.device_dropdown.grid(row=1, column=1, columnspan=2, sticky="ew", padx=5, pady=5)
        else:
            ttk.Label(self, text="No MIDI devices found").grid(row=1, column=1, columnspan=2, sticky="w", padx=5, pady=5)

        live_midi_frame = ttk.Frame(self)
        live_midi_frame.grid(row=2, column=0, columnspan=3, pady=10)
        live_midi_frame.columnconfigure(0, weight=1)
        live_midi_frame.columnconfigure(1, weight=1)
        self.start_live_button = ttk.Button(live_midi_frame, text="Start Live MIDI", command=self.start_live_midi)
        self.start_live_button.grid(row=0, column=0, padx=5, pady=5, sticky="ew")
        self.stop_live_button = ttk.Button(live_midi_frame, text="Stop Live MIDI", command=self.stop_live_midi, state=tk.DISABLED)
        self.stop_live_button.grid(row=0, column=1, padx=5, pady=5, sticky="ew")

        ttk.Label(self, text="MIDI File:").grid(row=3, column=0, sticky="e", padx=5, pady=5)
        self.midi_file_entry = ttk.Entry(self)
        self.midi_file_entry.grid(row=3, column=1, sticky="ew", padx=5, pady=5)
        self.browse_button = ttk.Button(self, text="Browse", command=self.browse_file)
        self.browse_button.grid(row=3, column=2, sticky="w", padx=5, pady=5)

        midi_file_frame = ttk.Frame(self)
        midi_file_frame.grid(row=4, column=0, columnspan=3, pady=5)
        midi_file_frame.columnconfigure(0, weight=1)
        midi_file_frame.columnconfigure(1, weight=1)
        self.play_midi_file_button = ttk.Button(midi_file_frame, text="Play MIDI File", command=self.play_midi_file)
        self.play_midi_file_button.grid(row=0, column=0, padx=5, pady=5, sticky="ew")
        self.stop_midi_file_button = ttk.Button(midi_file_frame, text="Stop MIDI File", command=self.stop_midi_file, state=tk.DISABLED)
        self.stop_midi_file_button.grid(row=0, column=1, padx=5, pady=5, sticky="ew")

        self.config_button = ttk.Button(self, text="Configuration", command=self.open_config_window)
        self.config_button.grid(row=5, column=0, columnspan=3, pady=10)

        ttk.Label(self, text="Log:").grid(row=6, column=0, sticky="w", padx=5, pady=5)
        self.log_text = scrolledtext.ScrolledText(self, height=10, state=tk.DISABLED)
        self.log_text.grid(row=7, column=0, columnspan=3, sticky="nsew", padx=5, pady=5)

        self.columnconfigure(1, weight=1)
        self.rowconfigure(7, weight=1)

        self.protocol("WM_DELETE_WINDOW", self.on_closing)
        self.after(100, self.process_log_queue)

    def process_log_queue(self):
        while True:
            try:
                record = self.log_queue.get_nowait()
                self.log_text.configure(state='normal')
                self.log_text.insert(tk.END, record + '\n')
                self.log_text.see(tk.END)
                self.log_text.configure(state='disabled')
            except queue.Empty:
                break
        self.after(100, self.process_log_queue)

    def browse_file(self):
        filename = filedialog.askopenfilename(
            initialdir="./",
            title="Select a MIDI File",
            filetypes=(("MIDI files", "*.mid"), ("all files", "*.*"))
        )
        if filename:
            self.midi_file_entry.delete(0, tk.END)
            self.midi_file_entry.insert(0, filename)

    def get_midi_devices(self):
        midi_in = rtmidi.MidiIn()
        ports = midi_in.get_ports()
        del midi_in
        return ports

    def start_live_midi(self):
        if not self.live_midi_thread or not self.live_midi_thread.is_alive():
            selected_wave = self.wave_type.get()
            selected_device_name = self.selected_device.get()
            self.log_queue.put(f"Starting live MIDI with wave type: {selected_wave}, device: {selected_device_name}")
            self.stop_live_midi_flag.clear()
            self.live_midi_thread = threading.Thread(target=_run_live_midi, args=(selected_wave, selected_device_name, self.stop_live_midi_flag, self.log_queue))
            self.live_midi_thread.daemon = True
            self.live_midi_thread.start()
            self.start_live_button.config(state=tk.DISABLED)
            self.stop_live_button.config(state=tk.NORMAL)

    def stop_live_midi(self):
        if self.live_midi_thread and self.live_midi_thread.is_alive():
            self.log_queue.put("Stopping live MIDI...")
            self.stop_live_midi_flag.set()
            self.start_live_button.config(state=tk.NORMAL)
            self.stop_live_button.config(state=tk.DISABLED)

    def play_midi_file(self):
        if not self.midi_player_thread or not self.midi_player_thread.is_alive():
            file_path = self.midi_file_entry.get()
            if os.path.exists(file_path) and file_path.endswith(".mid"):
                selected_wave = self.wave_type.get()
                self.log_queue.put(f"Playing MIDI file: {file_path} with wave type: {selected_wave}")
                self.play_midi_file_button.config(state=tk.DISABLED)
                self.stop_midi_file_button.config(state=tk.NORMAL)
                self.midi_player_thread = MidiPlayerThread(file_path, selected_wave, self.log_queue, on_finish=self.on_midi_playback_finished)
                self.midi_player_thread.daemon = True
                self.midi_player_thread.start()
            else:
                messagebox.showerror("Error", "Invalid MIDI file path.")

    def stop_midi_file(self):
        if self.midi_player_thread and self.midi_player_thread.is_alive():
            self.log_queue.put("Stopping MIDI file playback...")
            self.midi_player_thread.stop()
            self.play_midi_file_button.config(state=tk.NORMAL)
            self.stop_midi_file_button.config(state=tk.DISABLED)
            self.midi_player_thread = None
            self.log_queue.put("MIDI file playback stopped.")

    def on_midi_playback_finished(self):
        self.after(0, self.enable_stop_midi_button)

    def enable_stop_midi_button(self):
        self.play_midi_file_button.config(state=tk.NORMAL)
        self.stop_midi_file_button.config(state=tk.DISABLED)
        self.midi_player_thread = None
        self.log_queue.put("MIDI file playback automatically stopped.")

    def open_config_window(self):
        ConfigWindow(self)
        self.midi_devices = self.get_midi_devices()
        if self.midi_devices:
            self.device_dropdown['values'] = self.midi_devices
            if self.selected_device.get() not in self.midi_devices:
                self.selected_device.set(self.midi_devices[0])

    def on_closing(self):
        self.stop_live_midi()
        self.stop_midi_file()
        self.destroy()

if __name__ == '__main__':
    root = MainWindow()
    root.mainloop()