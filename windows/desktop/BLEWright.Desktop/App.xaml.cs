using System;
using System.Linq;
using System.Threading;
using System.Windows;

namespace BLEWright.Desktop
{
    public partial class App : Application
    {
        private const string SingleInstanceMutexName = @"Local\BLEWright.Desktop.Mutex";
        private const string ActivateEventName = @"Local\BLEWright.Desktop.Activate";

        private Mutex? _instanceMutex;
        private EventWaitHandle? _activateEvent;
        private Thread? _activateWatcherThread;
        private volatile bool _stoppingWatcher;
        private MainWindow? _mainWindow;

        protected override void OnStartup(StartupEventArgs e)
        {
            base.OnStartup(e);

            bool createdNew = false;
            _instanceMutex = new Mutex(initiallyOwned: true, SingleInstanceMutexName, out createdNew);
            if (!createdNew)
            {
                // Secondary launch: wake the primary window and exit without touching the service.
                try
                {
                    using EventWaitHandle existingEvent = EventWaitHandle.OpenExisting(ActivateEventName);
                    existingEvent.Set();
                }
                catch
                {
                }
                _instanceMutex.Dispose();
                _instanceMutex = null;
                Shutdown(0);
                return;
            }

            _activateEvent = new EventWaitHandle(initialState: false, EventResetMode.AutoReset, ActivateEventName);

            WorkstationContract contract = WorkstationContract.Load();
            _mainWindow = new MainWindow(contract);
            MainWindow = _mainWindow;

            _activateWatcherThread = new Thread(WatchExternalActivation)
            {
                IsBackground = true,
                Name = "BLEWrightActivateWatcher"
            };
            _activateWatcherThread.Start();

            bool startInBackground = e.Args.Any(a => string.Equals(a, "--background", StringComparison.OrdinalIgnoreCase));
            if (!startInBackground)
            {
                _mainWindow.ShowAndActivate();
            }
        }

        private void WatchExternalActivation()
        {
            while (!_stoppingWatcher && _activateEvent != null)
            {
                try
                {
                    if (_activateEvent.WaitOne(500) && !_stoppingWatcher)
                    {
                        Dispatcher.BeginInvoke(new Action(() => _mainWindow?.ShowAndActivate()));
                    }
                }
                catch
                {
                    break;
                }
            }
        }

        protected override void OnExit(ExitEventArgs e)
        {
            _stoppingWatcher = true;
            try { _activateEvent?.Set(); } catch { }
            try { _activateEvent?.Dispose(); } catch { }
            if (_instanceMutex != null)
            {
                try { _instanceMutex.ReleaseMutex(); } catch { }
                try { _instanceMutex.Dispose(); } catch { }
                _instanceMutex = null;
            }
            base.OnExit(e);
        }
    }
}
