"""
Agent/cron 包 — 定时任务

    jobs.py          按用户存放的任务文件（JobStore）
    schedule_tool.py schedule 工具：登记 / 查看 / 删除当前用户的任务
    scheduler.py     后台线程：到点后用原会话来源提交一轮新会话；邮件任务的拉信函数由装配注入
"""
