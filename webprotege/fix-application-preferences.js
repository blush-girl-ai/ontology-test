// 修复 WebProtégé 的「WebProtégé is not configured properly」横幅，并开通自助注册。
//
// 背景：横幅**与账号无关**，是 Mongo 里 `webprotege` 库的 `ApplicationPreferences`
// 三个字段没配（或配错）。服务器启动时读它来决定对外地址、通知邮箱与注册策略；
// 任何一项不合规，页面顶部就会挂红色横幅。
//
// 幂等：可重复执行。
// 执行：
//   docker cp .\fix-application-preferences.js webprotege-mongodb:/tmp/
//   docker exec webprotege-mongodb mongo --quiet /tmp/fix-application-preferences.js
//   docker restart webprotege
//
// 注意：容器内是 mongo 4.1 的 shell（不是 mongosh），脚本必须用 ES5 语法。

var d = db.getSiblingDB("webprotege");
var c = d.getCollection("ApplicationPreferences");

function ensure() {
    // 没有这条文档就建一条（_id 固定为 "Preferences"）
    c.update({_id: "Preferences"}, {$setOnInsert: {
        _id: "Preferences",
        applicationName: "WebProtege",
        maxUploadSize: NumberLong("9223372036854775807")
    }}, {upsert: true});
}

ensure();
var before = c.findOne({_id: "Preferences"});

print("=== before ===");
print("applicationLocation          = " + JSON.stringify(before.applicationLocation));
print("systemNotificationEmailAddress= '" + before.systemNotificationEmailAddress + "'");
print("accountCreationSetting       = " + before.accountCreationSetting);
print("projectCreationSetting       = " + before.projectCreationSetting);

c.update({_id: "Preferences"}, {$set: {
    // ① 对外访问地址：必须是**实际访问地址**。
    //    原值 {scheme:"https", host:"", port:443} 会让服务器拼出 "https://:443"，
    //    ApplicationSettingsChecker 判定 "Application host is not specified"。
    //    本机部署是 http://localhost:5000（宿主 5000 -> 容器 8080）。
    "applicationLocation.scheme": "http",
    "applicationLocation.host": "localhost",
    "applicationLocation.port": 5000,
    "applicationLocation.path": "",
    // ② 系统通知邮箱：**空字符串也算未配置**，横幅不会消失。
    "systemNotificationEmailAddress": "admin@example.com",
    // ③ 注册与建项目策略：字段缺失时默认 NOT_ALLOWED，
    //    登录页只有登录、没有「Sign Up」入口，就没法自助建号。
    "accountCreationSetting": "ACCOUNT_CREATION_ALLOWED",
    "projectCreationSetting": "EMPTY_PROJECT_CREATION_ALLOWED"
}}, {upsert: false});

var after = c.findOne({_id: "Preferences"});
print("=== after ===");
print("applicationLocation          = " + JSON.stringify(after.applicationLocation));
print("systemNotificationEmailAddress= '" + after.systemNotificationEmailAddress + "'");
print("accountCreationSetting       = " + after.accountCreationSetting);
print("projectCreationSetting       = " + after.projectCreationSetting);

print("--- 用户集合 ---");
print("Users count = " + d.getCollection("Users").count());
d.getCollection("Users").find({}, {_id: 1, realName: 1, emailAddress: 1}).forEach(function (u) {
    print("  " + JSON.stringify(u));
});
print("改完记得：docker restart webprotege");
