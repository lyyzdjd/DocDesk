public partial class Desk {
    static string Args(string mode){
        return "-B -I "+(Environment.GetEnvironmentVariable("DOCDESK_ISOLATED")=="1"?"-S ":"")+
            "\""+Path.Combine(tools,"host.py")+"\" "+mode;
    }
    static string SizeText(object value){
        double n=Convert.ToDouble(value)/1048576.0;
        return n>=1024?(n/1024).ToString("0.00")+" GiB":n.ToString("0.0")+" MiB";
    }
    void RefreshEngines(){
        int sel=engine.SelectedIndex;
        for(int i=2;i<engines.Length;i++){
            string home=Path.Combine(root,"engines",engines[i]);
            bool present=File.Exists(Path.Combine(home,"installed.ok"))&&File.Exists(Path.Combine(home,"Scripts",i==4?"mineru-kit.exe":"python.exe"));
            engine.Items[i]=new[]{"MarkItDown","Docling","MinerU"}[i-2]+(present?"  ·  已安装":"  ·  未安装");
        }
        engine.SelectedIndex=sel;
    }
    void Manage(){
        using(var form=new Form{Text="DocDesk  ·  环境与存储",Icon=this.Icon,ClientSize=new Size(680,519),
            Font=Face(9.5f),ForeColor=ink,BackColor=Color.FromArgb(242,247,249),StartPosition=FormStartPosition.CenterParent,
            FormBorderStyle=FormBorderStyle.FixedDialog,MinimizeBox=false,MaximizeBox=false}){
            var header=Add(form,new Panel{BackColor=ink},0,0,680,66);
            Title(header,"环境与存储",24,11,230,42,15,Color.White,true);
            Title(header,"DocDesk    /    "+version,506,15,160,35,10,Color.FromArgb(169,220,215));
            var actions=Add(form,new Panel{BackColor=Color.White},20,81,640,124);
            var statusLine=Title(actions,"正在检查本地组件…",14,5,610,39,10,ink,true);
            var selection=Add(actions,new ComboBox{DropDownStyle=ComboBoxStyle.DropDownList},15,52,149,32);
            selection.Items.AddRange(new string[]{"MarkItDown","Docling","MinerU","全部引擎"});selection.SelectedIndex=0;
            var onlyLocal=Add(actions,new CheckBox{Text="仅本地",Checked=true},180,47,94,34);
            Title(actions,"安装优先使用本地缓存。取消“仅本地”后，允许下载缺少的依赖。",15,87,609,27,9,muted);
            var messages=Add(form,new TextBox{ReadOnly=true,Multiline=true,ScrollBars=ScrollBars.Vertical,BackColor=Color.White,
                ForeColor=ink,BorderStyle=BorderStyle.FixedSingle},20,223,640,184);
            var controls=Add(form,new Panel(),20,419,640,45);
            var note=Title(form,"只清理项目中的无用 uv 缓存。不会移除引擎、模型或解析结果。",20,467,640,34,9,muted);
            bool busy=false;
            string link=null;
            var visit=Btn(controls,"打开发布页",508,0,132,()=>OpenFile(link));visit.Enabled=false;
            Action<string> execute=delegate(string task){
                if(busy)return;
                bool install=task.StartsWith("install ");
                busy=true;actions.Enabled=controls.Enabled=false;
                if(task!="status")messages.Text="正在处理，请稍候…";
                System.Threading.ThreadPool.QueueUserWorkItem(delegate{
                    string result="",updated=null,url=null;
                    try{
                        var psi=new ProcessStartInfo(Python(),Args(install?task:"manage "+task)){
                            WorkingDirectory=root,CreateNoWindow=true,UseShellExecute=false,RedirectStandardOutput=true,
                            RedirectStandardError=true,StandardOutputEncoding=Encoding.UTF8,StandardErrorEncoding=Encoding.UTF8};
                        psi.EnvironmentVariables["PYTHONUTF8"]="1";
                        using(var p=Process.Start(psi)){
                            var err=p.StandardError.ReadToEndAsync();
                            string stdout=p.StandardOutput.ReadToEnd();
                            p.WaitForExit();
                            if(install){
                                result=(p.ExitCode==0?"安装检查完成":"安装未完成")+"\r\n"+stdout+err.Result;
                            }else{
                                if(String.IsNullOrWhiteSpace(stdout))throw new Exception(err.Result);
                                var m=new JavaScriptSerializer().Deserialize<Dictionary<string,object>>(stdout);
                                if(m.ContainsKey("error"))throw new Exception((string)m["error"]);
                                if(task=="status"){
                                    var e=(Dictionary<string,object>)m["engines"];
                                    updated="MarkItDown  "+e["markitdown"]+"        Docling  "+e["docling"]+"        MinerU  "+e["mineru"];
                                    result="Python "+m["python"]+"    ·    uv "+((bool)m["uv"]?"可用":"未检测到")+"\r\n"+m["path"]+
                                        "\r\n\r\n扫描存储可统计引擎目录大小、共享文件和缓存独占量。\r\n检查更新仅访问 GitHub 最新稳定版信息，不会自动安装。";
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
                        if(updated!=null)statusLine.Text=updated;
                        if(install){RefreshEngines();statusLine.Text="安装结果见下方日志。点击刷新可重新检查版本。";}
                        messages.Text=result;busy=false;actions.Enabled=controls.Enabled=true;
                        if(task=="update"){link=url;visit.Enabled=link!=null;}
                    }));
                });
            };
            Btn(actions,"检查并安装",277,46,145,()=>execute("install "+new[]{"markitdown","docling","mineru","all"}[selection.SelectedIndex]+(onlyLocal.Checked?" --offline":"")),true);
            Btn(actions,"刷新",443,46,79,()=>execute("status"));
            Btn(actions,"查看目录",532,46,94,()=>OpenFile(root));
            Btn(controls,"扫描存储",0,0,142,()=>execute("storage"),true);
            Btn(controls,"清理无用缓存",154,0,154,()=>{
                if(MessageBox.Show(form,"使用 uv cache prune 清理项目的无用缓存？部分安装文件以后可能需要重新下载。","确认清理",MessageBoxButtons.YesNo,MessageBoxIcon.Question,MessageBoxDefaultButton.Button2)==DialogResult.Yes)
                    execute("prune --confirm");
            });
            Btn(controls,"检查更新",350,0,142,()=>execute("update"));
            form.FormClosing+=(s,e)=>{if(busy){e.Cancel=true;note.Text="操作进行中，请等待完成再关闭窗口。";}};
            form.Shown+=(s,e)=>execute("status");
            form.ShowDialog(this);
        }
    }
}
