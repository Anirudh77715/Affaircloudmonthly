# Run the Telegram bot on Render Free

Once deployed, the bot runs on Render and your PC can be off. Bot users can send a daily or monthly AffairsCloud link to receive a monthly study PDF.

1. Create a [private GitHub repository](https://github.com/new). Extract the deployment ZIP and use **Add file → Upload files** to upload its contents. Keep `render.yaml` at the repository root. Upload only the files in the ZIP.
2. In the [Render dashboard](https://dashboard.render.com/), select **New → Blueprint** and connect that private repository. Check that the service is on the **Free** plan. [Render Blueprint setup](https://render.com/docs/infrastructure-as-code#setup)
3. Paste your BotFather token into Render’s `TELEGRAM_BOT_TOKEN` prompt. Render generates the webhook secret. Save the Blueprint and wait for the service to go live. Keep the token in Render’s secret settings.
4. Send `/start` to your bot, then send an AffairsCloud link to test PDF delivery. Share your existing `https://t.me/<bot_username>` link.

Render checks `/health` to confirm the web server has started. Visit `/ready` on your service URL to check Telegram registration. If that endpoint returns a setup error, look for the Telegram setup message in the Render service logs.

The free service sleeps after 15 minutes without incoming traffic. The next request wakes it, which can take about a minute. [Render Free limits](https://render.com/docs/free#spinning-down-on-idle)
