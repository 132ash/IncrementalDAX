/* SPDX-License-Identifier: GPL-2.0 */
#define TRIAL_VERSION 1UL
#define ORIGINAL 0x35
#define CONTROL 0x62
#define REUSED 0x7a
#define HOLD_ANON    _IOW('D', 1, unsigned long)
#define MAKE_CONTROL _IO('D', 2)
#define CHECK_HELD   _IO('D', 3)
#define GET_VIEW     _IOW('D', 4, unsigned long)
#define RETIRE_VIEW  _IO('D', 5)
#define DROP_HELD    _IO('D', 6)
#define REJECTIONS   _IO('D', 7)
