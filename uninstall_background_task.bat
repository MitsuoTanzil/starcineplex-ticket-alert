@echo off
schtasks /Delete /TN "StarCineplexTicketAlert" /F
echo Removed StarCineplexTicketAlert background task.
pause
