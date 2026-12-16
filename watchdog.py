#!/usr/bin/env python3
"""
watchdog.py - Heartbeat monitor for redo_improved.py

Run this in a separate terminal alongside redo_improved.py.
It monitors the heartbeat file and alerts when the main process hangs.

Usage:
    python watchdog.py                     # Monitor only, sound alarm on hang
    python watchdog.py --restart           # Auto-restart redo_improved.py on hang
    python watchdog.py --max-age 180       # Alert after 3 minutes (default: 300s)
    python watchdog.py --check-interval 10 # Check every 10 seconds (default: 15s)

The heartbeat file (redo_heartbeat.json) is written by redo_improved.py
on each loop cycle. If it becomes stale, this script alerts the operator.
"""

import json
import os
import sys
import time
import signal
import subprocess
import argparse
import datetime


HEARTBEAT_FILE = "redo_heartbeat.json"

# ANSI color codes for terminal output
RED = "\033[91m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
BOLD = "\033[1m"
RESET = "\033[0m"
BLINK = "\033[5m"


def read_heartbeat():
    """Read the heartbeat file. Returns dict or None."""
    try:
        with open(HEARTBEAT_FILE, 'r') as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        return None
    except Exception:
        return None


def format_age(seconds):
    """Format seconds into human-readable string."""
    if seconds < 60:
        return f"{int(seconds)}s"
    elif seconds < 3600:
        return f"{int(seconds // 60)}m {int(seconds % 60)}s"
    else:
        return f"{int(seconds // 3600)}h {int((seconds % 3600) // 60)}m"


def sound_alarm(message="Order system needs attention"):
    """Sound an audible alarm on macOS."""
    try:
        os.system('afplay /System/Library/Sounds/Sosumi.aiff 2>/dev/null')
        os.system(f'say -v Samantha "{message}" 2>/dev/null')
        os.system('afplay /System/Library/Sounds/Sosumi.aiff 2>/dev/null')
    except:
        pass


def is_process_running(pid):
    """Check if a process with the given PID is still running."""
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def restart_redo(config_file="redo_config.txt"):
    """
    Attempt to restart redo_improved.py.
    Returns the new subprocess or None on failure.
    """
    print(f"{YELLOW}[Watchdog] Attempting to restart redo_improved.py...{RESET}")
    try:
        proc = subprocess.Popen(
            [sys.executable, "redo_improved.py", "--config", config_file],
            stdout=None,  # Inherit parent stdout
            stderr=None,  # Inherit parent stderr
        )
        print(f"{GREEN}[Watchdog] Restarted redo_improved.py (PID: {proc.pid}){RESET}")
        return proc
    except Exception as e:
        print(f"{RED}[Watchdog] Failed to restart: {e}{RESET}")
        return None


def clear_line():
    """Clear the current terminal line."""
    sys.stdout.write("\r\033[K")
    sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(
        description='Watchdog monitor for redo_improved.py heartbeat',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    python watchdog.py                     # Monitor and alert
    python watchdog.py --restart           # Auto-restart on hang  
    python watchdog.py --max-age 180       # 3 minute timeout
    python watchdog.py --quiet             # No sound, just terminal output
        """
    )
    parser.add_argument('--max-age', type=int, default=300,
                        help='Seconds before heartbeat is stale (default: 300)')
    parser.add_argument('--check-interval', type=int, default=15,
                        help='Seconds between checks (default: 15)')
    parser.add_argument('--restart', action='store_true',
                        help='Auto-restart redo_improved.py when hung')
    parser.add_argument('--restart-delay', type=int, default=10,
                        help='Seconds to wait before restarting (default: 10)')
    parser.add_argument('--config', type=str, default='redo_config.txt',
                        help='Config file to pass to restarted process')
    parser.add_argument('--quiet', action='store_true',
                        help='Suppress audible alarms')

    args = parser.parse_args()
    
    print(f"{BOLD}{'=' * 55}")
    print(f"  WATCHDOG MONITOR for redo_improved.py")
    print(f"{'=' * 55}{RESET}")
    print(f"  Heartbeat File:   {HEARTBEAT_FILE}")
    print(f"  Max Age:          {args.max_age}s ({args.max_age // 60}m {args.max_age % 60}s)")
    print(f"  Check Interval:   {args.check_interval}s")
    print(f"  Auto-Restart:     {'YES' if args.restart else 'NO'}")
    print(f"  Sound Alerts:     {'OFF' if args.quiet else 'ON'}")
    print(f"{'=' * 55}")
    print(f"  Press Ctrl+C to stop")
    print(f"{'=' * 55}\n")

    alarm_active = False
    alarm_count = 0
    restart_proc = None
    last_status = ""
    
    try:
        while True:
            heartbeat = read_heartbeat()
            now = time.time()
            now_str = datetime.datetime.now().strftime("%-I:%M:%S %p")
            
            if heartbeat is None:
                age = float('inf')
                step = "no file"
                pid = "?"
                loop_count = "?"
            else:
                age = now - heartbeat.get("timestamp_epoch", 0)
                step = heartbeat.get("loop_step", "?")
                pid = heartbeat.get("pid", "?")
                loop_count = heartbeat.get("loop_count", "?")
            
            if age <= args.max_age:
                # HEALTHY
                if alarm_active:
                    clear_line()
                    print(f"\n{GREEN}[Watchdog] {now_str} - RECOVERED after {alarm_count} alerts{RESET}")
                    alarm_active = False
                    alarm_count = 0
                
                # Show compact status on one line (overwrite previous)
                status = f"[Watchdog] {now_str} | {GREEN}OK{RESET} | age:{format_age(age)} | loop:{loop_count} | step:{step} | pid:{pid}"
                clear_line()
                sys.stdout.write(status)
                sys.stdout.flush()
                last_status = "ok"
                
            elif age <= args.max_age * 2:
                # WARNING - getting stale
                if last_status != "warning":
                    clear_line()
                    print(f"\n{YELLOW}[Watchdog] {now_str} - WARNING: heartbeat age {format_age(age)} (max: {format_age(args.max_age)}){RESET}")
                    print(f"{YELLOW}           Last step: {step} | PID: {pid}{RESET}")
                    last_status = "warning"
                
            else:
                # CRITICAL - hung
                if not alarm_active:
                    alarm_active = True
                    clear_line()
                    print(f"\n{RED}{BOLD}")
                    print(f"  {'!' * 50}")
                    print(f"  ALERT: redo_improved.py appears HUNG!")
                    print(f"  Last heartbeat: {format_age(age)} ago")
                    print(f"  Last step:      {step}")
                    print(f"  PID:            {pid}")
                    print(f"  {'!' * 50}")
                    print(f"{RESET}")
                
                alarm_count += 1
                
                # Sound alarm
                if not args.quiet:
                    sound_alarm("Order printer is hung. Please check.")
                
                # Check if process is actually dead
                if pid != "?" and not is_process_running(int(pid)):
                    clear_line()
                    print(f"{RED}[Watchdog] {now_str} - Process PID {pid} is DEAD{RESET}")
                    
                    if args.restart and restart_proc is None:
                        time.sleep(args.restart_delay)
                        restart_proc = restart_redo(args.config)
                        if restart_proc:
                            # Give it time to start and write first heartbeat
                            time.sleep(15)
                            restart_proc = None  # Reset so we can restart again if needed
                elif pid != "?":
                    clear_line()
                    print(f"{RED}[Watchdog] {now_str} - PID {pid} alive but HUNG (step: {step}) | alert #{alarm_count}{RESET}")
                    
                    if args.restart and alarm_count >= 3:
                        print(f"{YELLOW}[Watchdog] Killing hung process PID {pid}...{RESET}")
                        try:
                            os.kill(int(pid), signal.SIGTERM)
                            time.sleep(5)
                            # Check if it died
                            if is_process_running(int(pid)):
                                os.kill(int(pid), signal.SIGKILL)
                                time.sleep(2)
                        except Exception as e:
                            print(f"{RED}[Watchdog] Kill failed: {e}{RESET}")
                        
                        restart_proc = restart_redo(args.config)
                        if restart_proc:
                            time.sleep(15)
                            restart_proc = None
                            alarm_active = False
                            alarm_count = 0
                
                last_status = "critical"
            
            time.sleep(args.check_interval)
    
    except KeyboardInterrupt:
        clear_line()
        print(f"\n{CYAN}[Watchdog] Stopped by operator{RESET}")
        sys.exit(0)


if __name__ == "__main__":
    main()
