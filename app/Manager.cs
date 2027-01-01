public partial class Desk {
    static string Args(string mode){
        return "-B -I "+(Environment.GetEnvironmentVariable("DOCDESK_ISOLATED")=="1"?"-S ":"")+
            "\""+Path.Combine(tools,"host.py")+"\" "+mode;
    }
    static string SizeText(object value){
        double n=Convert.ToDouble(value)/1048576.0;
        return n>=1024?(n/1024).ToString("0.00")+" GiB":n.ToString("0.0")+" MiB";
    }
    static readonly string[] engineLabels={"MarkItDown","Docling","MinerU"};
    int refreshTicket;
    static Dictionary<string,object> ReadHealth(){
        var psi=new ProcessStartInfo(Python(),Args("manage status")){
            WorkingDirectory=root,CreateNoWindow=true,UseShellExecute=false,RedirectStandardOutput=true,
            RedirectStandardError=true,StandardOutputEncoding=Encoding.UTF8,StandardErrorEncoding=Encoding.UTF8};
        using(var p=Process.Start(psi)){
            var err=p.StandardError.ReadToEndAsync();
            string stdout=p.StandardOutput.ReadToEnd();
            p.WaitForExit();
            if(p.ExitCode!=0)throw new Exception(stdout+err.Result);
            return new JavaScriptSerializer().Deserialize<Dictionary<string,object>>(stdout);
        }
    }
    void ApplyHealth(Dictionary<string,object> m, Label[,] cells){
        var rows=(Dictionary<string,object>)m["details"];
        string[] fields={"deps","models","formulas","test","status"};
        int sel=engine.SelectedIndex;
        for(int i=0;i<3;i++){
            var row=(Dictionary<string,object>)rows[engines[i+2]];
            engine.Items[i+2]=engineLabels[i]+"  ·  "+row["status"];
            if(cells==null)continue;
            cells[i,0].Text=engineLabels[i]+"  "+row["version"];
            for(int j=0;j<fields.Length;j++){
                string value=row.ContainsKey(fields[j])?(string)row[fields[j]]:"—";
                var cell=cells[i,j+1];
                cell.Text=value;
                if(fields[j]=="test" && value=="成功" && row.ContainsKey("sample_device"))
                    cell.Text=(value+" "+row["sample_device"]).TrimEnd();
                cell.ForeColor=(value=="通过"||value=="成功"||value=="引擎已就绪")?teal:
                    (value.Contains("失败")||value.Contains("缺失")||value.Contains("不完整")||value.Contains("异常"))?Color.Firebrick:muted;
            }
        }
        engine.SelectedIndex=sel;
    }
    void RefreshEngines(){
        int ticket=++refreshTicket;
        System.Threading.ThreadPool.QueueUserWorkItem(delegate{
            try{
                var data=ReadHealth();
                BeginInvoke(new Action(delegate{if(ticket==refreshTicket)ApplyHealth(data,null);}));
            }catch(Exception){
                // The management dialog reports the full error on refresh.
                if(IsDisposed||!IsHandleCreated)return;
                try{BeginInvoke(new Action(delegate{
                    if(ticket==refreshTicket)for(int i=0;i<3;i++)engine.Items[i+2]=engineLabels[i]+"  ·  待检查";
                }));}catch(InvalidOperationException){}
            }
        });
    }
    void Manage(){
        using(var form=new Form{Text="DocDesk  ·  环境与存储",Icon=this.Icon,ClientSize=new Size(736,617),
            Font=Face(9.5f),ForeColor=ink,BackColor=Color.FromArgb(242,247,249),StartPosition=FormStartPosition.CenterParent,
            FormBorderStyle=FormBorderStyle.FixedDialog,MinimizeBox=false,MaximizeBox=false}){
            var header=Add(form,new Panel{BackColor=ink},0,0,736,60);
            Title(header,"环境与存储",24,11,230,42,15,Color.White,true);
            Title(header,"DocDesk    /    "+version,548,12,168,35,10,Color.FromArgb(169,220,215));
            ++refreshTicket;
            var grid=Add(form,new Panel{BackColor=Color.White},20,73,696,128);
            var cells=new Label[3,6];
            int[] cols={10,163,243,378,462,548,690};
            string[] headers={"引擎 / 版本","程序依赖","基础模型","公式增强","样例解析","综合状态"};
            for(int j=0;j<headers.Length;j++){
                Title(grid,headers[j],cols[j],2,cols[j+1]-cols[j],29,9,ink,true);
                for(int i=0;i<3;i++)cells[i,j]=Title(grid,j==0?engineLabels[i]:"待检查",cols[j],31+31*i,cols[j+1]-cols[j],30,9,muted,j==5);
            }
            var actions=Add(form,new Panel{BackColor=Color.White},20,211,696,90);
            var selection=Add(actions,new ComboBox{DropDownStyle=ComboBoxStyle.DropDownList},12,14,112,30);
            selection.Items.AddRange(new string[]{"MarkItDown","Docling","MinerU","全部引擎"});selection.SelectedIndex=3;
            var operation=Add(actions,new ComboBox{DropDownStyle=ComboBoxStyle.DropDownList},129,14,186,30);
            operation.Items.AddRange(new string[]{"检查并安装依赖","离线检查模型完整性","联网补齐缺失模型","离线执行样例测试","联网安装、补齐并验证"});operation.SelectedIndex=1;
            var onlyLocal=Add(actions,new CheckBox{Text="仅本地",Checked=true},320,9,80,34);
            var keepCache=Add(actions,new CheckBox{Text="保留 uv 缓存",Checked=false},405,9,150,34);
            var hint=Title(actions,"",12,49,674,32,9,muted);
            Action explain=delegate{
                int i=operation.SelectedIndex;
                bool dependencies=i==0||i==4;
                onlyLocal.Visible=onlyLocal.Enabled=i==0;
                keepCache.Visible=keepCache.Enabled=dependencies;
                string cacheHint=dependencies?
                    (keepCache.Checked?"已勾选保留 uv 缓存，便于之后离线修复或重装。":
                    "未勾选时安装成功后会自动清理 uv 缓存；之后离线修复或重装可能需联网补包。"):"";
                hint.Text=i==3?"离线运行样例 PDF。Docling 公式模型可用时启用增强，不读取你的文档。纯检查与样例测试不会清理 uv 缓存。":
                    i==1?"分别检查基础模型和 Docling 公式模型。刷新只读取上次有效结果。纯检查不会清理 uv 缓存。":
                    i==2?"补齐缺失模型，不改动程序依赖，也不会清理 uv 缓存。可能需要数 GB。":
                    i==0?"优先复用本机依赖。取消“仅本地”允许下载缺少的依赖包，不下载模型。 "+cacheHint:
                    "联网安装依赖、补齐模型并验证。可能需要数 GB。 "+cacheHint;
            };
            onlyLocal.CheckedChanged+=(s,e)=>explain();keepCache.CheckedChanged+=(s,e)=>explain();operation.SelectedIndexChanged+=(s,e)=>explain();explain();
            var messages=Add(form,new TextBox{ReadOnly=true,Multiline=true,ScrollBars=ScrollBars.Vertical,BackColor=Color.White,
                ForeColor=ink,BorderStyle=BorderStyle.FixedSingle},20,312,696,190);
            var controls=Add(form,new Panel(),20,513,696,45);
            var note=Title(form,"就绪要求依赖、模型和样例解析全部通过。MarkItDown 无需独立模型。",20,563,696,38,9,muted);
            bool busy=false;
            string cancelPath=null;
            var cancel=Btn(form,"停止",628,513,88,()=>{
                if(cancelPath!=null)File.WriteAllText(cancelPath,"stop");
                note.Text="正在停止，请等待当前步骤退出。";
            });cancel.Visible=false;cancel.BringToFront();
            string link=null;
            var visit=Btn(controls,"打开发布页",474,0,130,()=>OpenFile(link));visit.Enabled=false;
            Action<string> execute=delegate(string task){
                if(busy)return;
                bool install=task.StartsWith("install ");
                busy=true;actions.Enabled=controls.Enabled=false;
                if(install){
                    cancelPath=Path.Combine(Path.GetTempPath(),"docdesk-"+Guid.NewGuid().ToString("N")+".stop");
                    cancel.Visible=true;note.Text="正在处理…";messages.Clear();
                }
                if(!install)messages.Text="正在处理，请稍候…";
                System.Threading.ThreadPool.QueueUserWorkItem(delegate{
                    string result="",url=null;
                    Dictionary<string,object> health=null;
                    try{
                        var psi=new ProcessStartInfo(Python(),Args(install?task:"manage "+task)){
                            WorkingDirectory=root,CreateNoWindow=true,UseShellExecute=false,RedirectStandardOutput=true,
                            RedirectStandardError=true,StandardOutputEncoding=Encoding.UTF8,StandardErrorEncoding=Encoding.UTF8};
                        psi.EnvironmentVariables["PYTHONUTF8"]="1";
                        if(install)psi.EnvironmentVariables["DOCDESK_INSTALL_STOP"]=cancelPath;
                        using(var p=Process.Start(psi)){
                            var err=p.StandardError.ReadToEndAsync();
                            if(install){
                                string line;
                                while((line=p.StandardOutput.ReadLine())!=null){
                                    string chunk=line+"\r\n";
                                    form.BeginInvoke(new Action(()=>messages.AppendText(chunk)));
                                }
                            }
                            string stdout=install?"":p.StandardOutput.ReadToEnd();
                            p.WaitForExit();
                            if(install){
                                result=err.Result+(p.ExitCode==0?"所选操作完成":p.ExitCode==2?"操作已停止":"部分检查未通过，请查看上方日志");
                                health=ReadHealth();
                            }else{
                                if(String.IsNullOrWhiteSpace(stdout))throw new Exception(err.Result);
                                var m=new JavaScriptSerializer().Deserialize<Dictionary<string,object>>(stdout);
                                if(m.ContainsKey("error"))throw new Exception((string)m["error"]);
                                if(task=="status"){
                                    health=m;
                                    result="Python "+m["python"]+"    ·    uv "+((bool)m["uv"]?"可用":"未检测到")+"\r\n"+m["path"]+
                                        "\r\n\r\n选择上方引擎和操作，然后点击执行。初次使用可选择“一键安装、补齐并验证”。\r\n表格显示上次有效结果，程序或模型变化后请重新验证。";
                                }else if(task=="storage"){
                                    result="引擎目录  /  文件数据量\r\n按路径合计    "+SizeText(m["logical"])+"      去重后    "+SizeText(m["unique"])+
                                        "\r\n硬链接重复统计    "+SizeText(Convert.ToInt64(m["logical"])-Convert.ToInt64(m["unique"]))+
                                        "\r\n缓存独占估算    "+SizeText(m["cache_only"])+"（清理无用缓存通常只能释放其中一部分）\r\n";
                                    foreach(var entry in (Dictionary<string,object>)m["folders"])
                                        result+="\r\n"+entry.Key.PadRight(20)+"    "+SizeText(entry.Value);
                                    if(Convert.ToInt32(m["errors"])>0)result+="\r\n部分文件无法统计，结果不完整。";
                                }else if(task=="update"){
                                    url=(string)m["url"];
                                    result=((bool)m["newer"]?"发现新版本":"没有更新的稳定版")+"\r\n当前版本   "+version+
                                        "\r\n最新发布   "+m["latest"]+"\r\n\r\n"+url;
                                }else result=(string)m["message"];
                            }
                        }
                    }catch(Exception ex){result="未完成  "+ex.Message;}
                    form.BeginInvoke(new Action(delegate{
                        if(health!=null)ApplyHealth(health,cells);
                        if(install){
                            cancel.Visible=false;
                            try{File.Delete(cancelPath);}catch(IOException){}
                            cancelPath=null;messages.AppendText(result+"\r\n");note.Text="完成情况见上方各引擎的综合状态。";
                        }else messages.Text=result;
                        busy=false;actions.Enabled=controls.Enabled=true;
                        if(task=="update"){link=url;visit.Enabled=link!=null;}
                    }));
                });
            };
            Btn(actions,"执行",559,9,70,()=>{
                string action=new[]{"install","models","download","test","setup"}[operation.SelectedIndex];
                string target=new[]{"markitdown","docling","mineru","all"}[selection.SelectedIndex];
                bool offline=action=="models"||action=="test"||(action=="install"&&onlyLocal.Checked);
                bool keep=keepCache.Checked&&(action=="install"||action=="setup");
                execute("install "+target+" --action "+action+(offline?" --offline":"")+(keep?" --keep-cache":""));
            },true);
            Btn(actions,"刷新",633,9,58,()=>execute("status"));
            Btn(controls,"目录",614,0,80,()=>OpenFile(root));
            Btn(controls,"扫描存储",0,0,142,()=>execute("storage"),true);
            Btn(controls,"清理无用缓存",154,0,154,()=>{
                if(MessageBox.Show(form,"使用 uv cache prune 清理项目的无用缓存？清理后离线修复或重装可能需重新联网下载依赖；缓存正被其他操作占用时 uv 会等待（超时后报错）。手动清理不显示停止按钮。","确认清理",MessageBoxButtons.YesNo,MessageBoxIcon.Question,MessageBoxDefaultButton.Button2)==DialogResult.Yes)
                    execute("prune --confirm");
            });
            Btn(controls,"检查更新",318,0,146,()=>execute("update"));
            form.FormClosing+=(s,e)=>{if(busy){e.Cancel=true;note.Text="操作进行中，请等待完成再关闭窗口。";}};
            form.Shown+=(s,e)=>execute("status");
            form.ShowDialog(this);
        }
    }
}
